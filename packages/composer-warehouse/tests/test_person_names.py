"""Splitting persons' names in silver: at ingest, and refined from the entity's
other records by :func:`refresh_person_names` (see :mod:`composer_warehouse.persons.names`)."""

from dataclasses import replace
from typing import Any

from composer_models import Entity
from composer_schema import EntityDocument
from composer_warehouse.derived import refresh_derived
from composer_warehouse.persons.corpus import load_records, printed_name
from composer_warehouse.persons.names import refresh_person_names, stated_names, surname_field
from composer_warehouse.testing import FakeSource, ingest_source, mention, person
from sqlalchemy import select, update
from sqlalchemy.orm import Session


def _parts(session: Session) -> dict[str, tuple[str | None, str | None, str | None]]:
    """label -> (given name, surname, how the surname was found), per person."""
    return {
        e.label: (e.given_name, e.surname, e.name_source)
        for e in session.scalars(select(Entity).where(Entity.kind == "person"))
    }


def _with_raw(doc: EntityDocument, raw: dict[str, Any]) -> EntityDocument:
    return replace(doc, raw=raw)


def test_ingest_splits_a_name_when_it_mints_the_person(session: Session) -> None:
    ingest_source(
        session,
        FakeSource(
            records=(
                person("Brahms, Johannes"),
                person("Claude Debussy"),
                mention("Night and Day", "Porter, Cole"),
                person("Josquin"),
            )
        ),
    )
    assert _parts(session) == {
        "Johannes Brahms": ("Johannes", "Brahms", "comma"),
        "Claude Debussy": ("Claude", "Debussy", "heuristic"),
        "Cole Porter": ("Cole", "Porter", "comma"),
        "Josquin": (None, None, None),
    }


def test_a_record_printed_surname_first_splits_the_entitys_label(session: Session) -> None:
    """Wikidata names him "Ralph Vaughan Williams" first; IMSLP's "Vaughan
    Williams, Ralph" is the same name, keyed alike, and says where the surname
    starts. Under a QID the two are different entities with one name key, and
    the evidence is pooled across them."""
    ingest_source(
        session,
        FakeSource(
            records=(
                person("Ralph Vaughan Williams", url="https://www.wikidata.org/wiki/Q207714"),
                person("Ralph Vaughan Williams", external_id="programme:rvw"),
            ),
            name="first",
        ),
    )
    assert set(_parts(session).values()) == {("Ralph Vaughan", "Williams", "heuristic")}
    ingest_source(session, FakeSource(records=(person("Vaughan Williams, Ralph"),), name="imslp"))

    stats = refresh_person_names(session)

    assert set(_parts(session).values()) == {("Ralph", "Vaughan Williams", "record")}
    assert stats.by_source["record"] == 2
    assert {e.label for e in session.scalars(select(Entity))} >= {"Ralph Vaughan Williams"}


def test_a_composer_printed_surname_first_on_a_work_mention_counts_too(session: Session) -> None:
    ingest_source(session, FakeSource(records=(person("Ralph Vaughan Williams"),), name="first"))
    ingest_source(session, FakeSource(records=(mention("The Lark Ascending", "Vaughan Williams, Ralph"),)))
    refresh_person_names(session)
    assert _parts(session) == {"Ralph Vaughan Williams": ("Ralph", "Vaughan Williams", "record")}


def test_a_sources_own_name_fields_split_the_name(session: Session) -> None:
    ingest_source(
        session,
        FakeSource(
            records=(
                _with_raw(
                    person("Annie d'Arco Mendes"), {"last_name": "d'Arco Mendes", "first_name": "Annie"}
                ),
                _with_raw(person("Aaron Copland"), {"given_name": "Aaron", "family_name": "Copland"}),
                _with_raw(
                    person("Ralph Vaughan Williams"),
                    {"name": "Vaughan Williams", "complete_name": "Ralph Vaughan Williams"},
                ),
                # a field that is not how the label ends is not used
                _with_raw(person("Lazar Berman"), {"last_name": "Bermann", "first_name": "Lazar"}),
            )
        ),
    )
    refresh_person_names(session)
    assert _parts(session) == {
        "Annie d'Arco Mendes": ("Annie", "d'Arco Mendes", "source_fields"),
        "Aaron Copland": ("Aaron", "Copland", "source_fields"),
        "Ralph Vaughan Williams": ("Ralph", "Vaughan Williams", "source_fields"),
        "Lazar Berman": ("Lazar", "Berman", "heuristic"),
    }


def test_surname_field_reads_the_fields_sources_use() -> None:
    assert surname_field({"last_name": " Braginsky ", "first_name": "Alexander"}) == "Braginsky"
    assert surname_field({"family_name": "Copland"}) == "Copland"
    assert surname_field({"name": "Bach, J.C.", "complete_name": "Johann Christian Bach"}) == "Bach"
    assert surname_field({"name": "Camargo Guarnieri", "complete_name": "Camargo Guarnieri"}) is None
    assert surname_field({"name": "Bach"}) is None
    assert surname_field(["Bach"]) is None


def test_the_labels_own_comma_outranks_every_other_source(session: Session) -> None:
    ingest_source(
        session,
        FakeSource(
            records=(
                person("Maxwell Davies, Peter"),
                _with_raw(person("Peter Maxwell Davies", external_id="pf"), {"last_name": "Davies"}),
                _with_raw(person("Peter Maxwell Davies", external_id="wd"), _wikidata_names(["Davies"])),
            )
        ),
    )
    refresh_person_names(session)
    assert _parts(session) == {"Peter Maxwell Davies": ("Peter", "Maxwell Davies", "comma")}


def _wikidata_names(family: list[str], given: list[str] | None = None) -> dict[str, Any]:
    """A wikidata record's raw names, as ``fetch_names`` lists them."""
    raw: dict[str, Any] = {
        "family_names": [{"item": f"Q{i}", "label": name} for i, name in enumerate(family)]
    }
    if given:
        raw["given_names"] = [
            {"item": f"Q{100 + i}", "label": name, "ordinal": i + 1} for i, name in enumerate(given)
        ]
    return raw


def test_wikidata_family_names_outrank_another_records_comma(session: Session) -> None:
    """A library prints Tan Dun "Dun, Tan", turning round a name that is
    already family-name-first. Wikidata's family name "Tan" (P734) is about
    the person, and wins over that printing for him and his plain-keyed twin."""
    tan_dun = person("Tan Dun", url="https://www.wikidata.org/wiki/Q314176")
    ingest_source(
        session,
        FakeSource(
            records=(
                _with_raw(tan_dun, _wikidata_names(["Tan"])),
                person("Tan Dun", external_id="programme"),
            ),
            name="wikidata",
        ),
    )
    ingest_source(session, FakeSource(records=(mention("Water Passion", "Dun, Tan"),), name="imslp"))

    stats = refresh_person_names(session)

    assert set(_parts(session).values()) == {("Dun", "Tan", "wikidata")}
    assert stats.by_source["wikidata"] == 2
    assert refresh_person_names(session).changed == 0


def test_wikidata_family_names_split_double_surnames_and_keep_the_labels_spelling(
    session: Session,
) -> None:
    ingest_source(
        session,
        FakeSource(
            records=(
                _with_raw(person("Pedro Sanjuán Nortes"), _wikidata_names(["Sanjuán"], ["Pedro"])),
                _with_raw(
                    person("Ralph Vaughan Williams"), _wikidata_names(["Williams", "Vaughan"], ["Ralph"])
                ),
                _with_raw(person("Antonín Dvořák"), _wikidata_names(["Dvorak"], ["Antonin"])),
                # transliterated otherwise: the other rules split it
                _with_raw(person("Sergei Rachmaninoff"), _wikidata_names(["Rakhmaninov"], ["Sergey"])),
            )
        ),
    )
    refresh_person_names(session)
    assert _parts(session) == {
        "Pedro Sanjuán Nortes": ("Pedro", "Sanjuán Nortes", "wikidata"),
        "Ralph Vaughan Williams": ("Ralph", "Vaughan Williams", "wikidata"),
        "Antonín Dvořák": ("Antonín", "Dvořák", "wikidata"),
        "Sergei Rachmaninoff": ("Sergei", "Rachmaninoff", "heuristic"),
    }


def test_a_record_that_tells_more_than_wikidata_keeps_its_split(session: Session) -> None:
    """Wikidata states "Davies" where a library prints "Maxwell Davies, Peter",
    and only the maiden name "Taaffe" where it prints "Zwilich, Ellen Taaffe":
    neither contradicts the printing, which knows more."""
    ingest_source(
        session,
        FakeSource(
            records=(
                _with_raw(person("Peter Maxwell Davies"), _wikidata_names(["Davies"], ["Peter", "Maxwell"])),
                _with_raw(person("Ellen Taaffe Zwilich"), _wikidata_names(["Taaffe"], ["Ellen"])),
            ),
            name="wikidata",
        ),
    )
    ingest_source(
        session,
        FakeSource(
            records=(
                mention("Worldes Blis", "Maxwell Davies, Peter", "m1"),
                mention("Symphony No. 1", "Zwilich, Ellen Taaffe", "m2"),
            ),
            name="imslp",
        ),
    )
    refresh_person_names(session)
    assert _parts(session) == {
        "Peter Maxwell Davies": ("Peter", "Maxwell Davies", "record"),
        "Ellen Taaffe Zwilich": ("Ellen Taaffe", "Zwilich", "record"),
    }


def test_wikidata_family_names_make_no_bare_name_a_known_surname(session: Session) -> None:
    """Wikidata's family names include given names ("Mary"); a bare "Mary" is
    not made a surname by them, while "Brahms", printed "Brahms, Johannes"
    elsewhere, still is when Wikidata splits him."""
    ingest_source(
        session,
        FakeSource(
            records=(
                _with_raw(person("Anne Mary"), _wikidata_names(["Mary"], ["Anne"])),
                _with_raw(person("Johannes Brahms"), _wikidata_names(["Brahms"], ["Johannes"])),
                person("Mary", external_id="mary"),
                person("Brahms", external_id="brahms"),
            ),
            name="wikidata",
        ),
    )
    ingest_source(session, FakeSource(records=(mention("Symphony No. 4", "Brahms, Johannes"),), name="imslp"))
    refresh_person_names(session)
    parts = _parts(session)
    assert parts["Johannes Brahms"] == ("Johannes", "Brahms", "wikidata")
    assert parts["Brahms"] == (None, "Brahms", "known_surname")
    assert parts["Mary"] == (None, None, None)


def test_a_wikidata_split_leaves_what_the_person_model_reads(session: Session) -> None:
    ingest_source(session, FakeSource(records=(_with_raw(person("Tan Dun"), _wikidata_names(["Tan"])),)))
    before = [(r.label, r.name) for r in load_records(session)]
    refresh_person_names(session)
    assert _parts(session) == {"Tan Dun": ("Dun", "Tan", "wikidata")}
    assert [(r.label, r.name) for r in load_records(session)] == before


def test_stated_names_reads_a_wikidata_records_names_in_order() -> None:
    assert stated_names(_wikidata_names(["Vaughan", "Williams"], ["Ralph"])) == (
        ("Vaughan", "Williams"),
        ("Ralph",),
    )
    assert stated_names({"family_names": [{"label": " Tan "}, {"label": ""}, "Tan", {}]}) == (("Tan",), ())
    assert stated_names({"given_names": [{"label": "Ralph"}]}) is None  # no family name, no evidence
    assert stated_names({"family_names": "Tan"}) is None
    assert stated_names(["Tan"]) is None


def test_a_single_name_others_are_split_at_is_a_surname(session: Session) -> None:
    ingest_source(
        session,
        FakeSource(
            records=(
                person("Brahms, Johannes"),
                mention("Symphony No. 4", "Brahms", "m1"),
                mention("Missa Pange lingua", "Josquin", "m2"),
            )
        ),
    )
    refresh_person_names(session)
    parts = _parts(session)
    assert parts["Brahms"] == (None, "Brahms", "known_surname")
    assert parts["Josquin"] == (None, None, None)


def test_the_pass_splits_persons_minted_before_names_were_split_and_settles(session: Session) -> None:
    """A silver built before the name columns has printed labels and no parts:
    the pass turns them round and splits them, and a second run changes nothing."""
    ingest_source(session, FakeSource(records=(person("Porter, Cole"), person("Claude Debussy"))))
    session.execute(
        update(Entity)
        .where(Entity.label == "Cole Porter")
        .values(label="Porter, Cole", given_name=None, surname=None, sort_name=None, name_source=None)
    )
    session.execute(
        update(Entity)
        .values(given_name=None, surname=None, sort_name=None)
        .where(Entity.label == "Claude Debussy")
    )
    session.execute(update(Entity).values(name_source=None).where(Entity.label == "Claude Debussy"))
    session.commit()
    key = session.scalar(select(Entity.dedup_key).where(Entity.label == "Porter, Cole"))

    first = refresh_person_names(session)
    porter = session.scalars(select(Entity).where(Entity.label == "Cole Porter")).one()
    assert (porter.dedup_key, porter.sort_name, porter.name_source) == (key, "Porter, Cole", "comma")
    assert _parts(session)["Claude Debussy"] == ("Claude", "Debussy", "heuristic")
    assert first.changed == 2
    assert refresh_person_names(session).changed == 0


def test_refresh_derived_runs_the_pass(session: Session) -> None:
    ingest_source(session, FakeSource(records=(person("Ralph Vaughan Williams"),), name="first"))
    ingest_source(session, FakeSource(records=(person("Vaughan Williams, Ralph"),)))
    assert refresh_derived(session).person_names.by_source["record"] == 1


def test_a_renamed_record_is_split_like_a_new_one(session: Session) -> None:
    """A record whose content changes renames its entity (a cosmetic rename
    under the same id); the new name is cleaned and split like a new one."""
    ingest_source(session, FakeSource(records=(person("Porter, Cole", external_id="p1"),)))
    renamed = _with_raw(person("[Porter, Cole]", external_id="p1"), {"id": "changed"})
    ingest_source(session, FakeSource(records=(renamed,)))
    assert _parts(session) == {"Cole Porter": ("Cole", "Porter", "comma")}


def test_the_person_model_reads_the_name_as_printed(session: Session) -> None:
    """Ingest labels "Beethoven, Ludwig van" in natural order, but the person
    model parses the printed form, comma and all, as it always has."""
    ingest_source(
        session, FakeSource(records=(person("Beethoven, Ludwig van"), person("Ludwig van Beethoven Jr")))
    )
    by_label = {e.label: e for e in session.scalars(select(Entity).where(Entity.kind == "person"))}
    assert printed_name(by_label["Ludwig van Beethoven"]) == "Beethoven, Ludwig van"
    assert printed_name(by_label["Ludwig van Beethoven Jr"]) == "Ludwig van Beethoven Jr"
    records = {r.label: r for r in load_records(session)}
    assert set(records) == {"Beethoven, Ludwig van", "Ludwig van Beethoven Jr"}
    assert records["Beethoven, Ludwig van"].name.normalized == "beethoven ludwig van"
