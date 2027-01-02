"""Anchoring person identity on Wikidata before pairwise matching (#205)."""

import uuid
from dataclasses import replace

import pytest
from composer_models import Entity, PersonMatch
from composer_schema import EntityDocument, SourceClaim
from composer_warehouse.persons import AuthorityIndex, dedupe_persons, load_records, parse_name
from composer_warehouse.persons.authority import authority_candidates, name_keys
from composer_warehouse.persons.corpus import PersonRecord, printed_name
from composer_warehouse.persons.match import AUTO_THRESHOLD
from composer_warehouse.testing import FakeSource, ingest_source, person
from sqlalchemy import select
from sqlalchemy.orm import Session


def _ingest(session: Session, *people: EntityDocument, name: str = "fake") -> None:
    ingest_source(session, FakeSource(name=name, records=people))


def _wikidata(label: str, qid: str, *claims: SourceClaim) -> EntityDocument:
    """A person record keyed by its QID, as ingest keys a wikidata page."""
    return person(label, *claims, external_id=qid, url=f"https://www.wikidata.org/wiki/{qid}")


def _dates(born: str, died: str | None = None) -> tuple[SourceClaim, ...]:
    claims = [SourceClaim("born_on", value=born)]
    if died:
        claims.append(SourceClaim("died_on", value=died))
    return tuple(claims)


def _alias(value: str) -> SourceClaim:
    return SourceClaim("also_known_as", value=value)


def _crowd(n: int = 40) -> list[EntityDocument]:
    """Filler sharing one common surname, so the corpus has term frequencies."""
    return [person(f"Smith, Filler{i}") for i in range(n)]


def _by_label(session: Session) -> dict[str, Entity]:
    """Persons by the name as printed (see ``printed_name``), which these tests ingest."""
    return {printed_name(e): e for e in session.scalars(select(Entity).where(Entity.kind == "person"))}


def _record(label: str, *aliases: str, qid: str | None = None) -> PersonRecord:
    return PersonRecord(
        entity_id=uuid.uuid4(),
        label=label,
        name=parse_name(label),
        aliases=tuple(parse_name(alias) for alias in aliases),
        wikidata_ids=frozenset({qid} if qid else ()),
    )


def test_name_keys_ignore_word_order_and_particles_but_not_initials() -> None:
    assert name_keys(_record("Beethoven, Ludwig van")) & name_keys(_record("Ludwig van Beethoven"))
    assert not name_keys(_record("Bach, J.S.")) & name_keys(_record("Bach, Johann Sebastian"))


def test_a_bare_surname_is_never_looked_up() -> None:
    """ "Mozart" names more than one Mozart; it cannot pick one (#202)."""
    assert name_keys(_record("Mozart")) == frozenset()
    index = AuthorityIndex.build([_record("Wolfgang Amadeus Mozart", "Mozart", qid="Q254")])
    assert index.lookup(_record("Mozart")) == frozenset()


def test_the_index_finds_an_item_by_alias_and_by_a_reversed_reading() -> None:
    index = AuthorityIndex.build(
        [
            _record("Pyotr Ilyich Tchaikovsky", "Peter Ilyich Tchaikovsky", qid="Q7315"),
            _record("Ye Xiaogang", qid="Q8053045"),
        ]
    )
    assert index.lookup(_record("Tchaikovsky, Peter Ilyich")) == {"Q7315"}
    assert index.lookup(_record("Xiaogang Ye")) == {"Q8053045"}
    assert index.lookup(_record("Peter Tchaikovsky")) == frozenset()


def test_a_name_held_by_several_items_finds_them_all() -> None:
    index = AuthorityIndex.build(
        [_record("John Williams", qid="Q131285"), _record("John Williams", qid="Q311987")]
    )
    assert index.lookup(_record("Williams, John")) == {"Q131285", "Q311987"}


def test_a_spelling_naming_one_item_is_anchored_to_it(session: Session) -> None:
    _ingest(
        session,
        _wikidata(
            "Pyotr Ilyich Tchaikovsky",
            "Q7315",
            _alias("Peter Ilyich Tchaikovsky"),
            *_dates("1840-05-07", "1893-11-06"),
        ),
        *_crowd(),
    )
    _ingest(session, person("Tchaikovsky, Peter Ilyich", *_dates("1840", "1893")), name="other")
    result = dedupe_persons(session)

    people = _by_label(session)
    anchor = people["Pyotr Ilyich Tchaikovsky"]
    assert people["Tchaikovsky, Peter Ilyich"].canonical_entity_id == anchor.id
    row = session.scalars(select(PersonMatch)).one()
    assert row.status == "auto_linked"
    assert row.method is not None and row.method.startswith("authority+given:exact")
    assert (result.anchor.linked, result.anchor.queued, result.anchor.ambiguous) == (1, 0, 0)
    assert result.anchor.resolution.authority == 1


def test_the_anchor_is_scored_not_trusted(session: Session) -> None:
    """A name lookup proposes the pair; the model still decides it. A record
    named like the item but born half a century later is someone else."""
    _ingest(
        session,
        _wikidata("Pyotr Ilyich Tchaikovsky", "Q7315", *_dates("1840", "1893")),
        *_crowd(),
    )
    _ingest(session, person("Tchaikovsky, Pyotr Ilyich", *_dates("1890", "1950")), name="other")
    result = dedupe_persons(session)

    assert result.anchor.linked == 0
    assert all(e.canonical_entity_id is None for e in _by_label(session).values())


def _williamses() -> list[EntityDocument]:
    return [
        _wikidata("John Williams", "Q131285", *_dates("1932-02-08")),
        _wikidata("John Williams", "Q311987", *_dates("1941-04-24")),
    ]


def test_a_name_several_items_hold_stays_unlinked(session: Session) -> None:
    """The "John Williams" case: the composer and the guitarist both carry the
    name, so a record carrying only it is a detectable "cannot resolve", not a
    coin flip. Its birth year matches only the composer, but the guitarist's is
    nine years off, not a different lifetime, so dates rule neither out. The
    model links it to the composer and nothing else, and the namesake guard of #202, which needs links to
    two items, never fires: the hold is what keeps it unlinked."""
    _ingest(session, *_williamses(), *_crowd())
    _ingest(
        session,
        person("Williams, John", *_dates("1932-02-08")),
        name="other",
    )
    result = dedupe_persons(session)

    assert result.anchor.ambiguous == 1
    assert result.anchor.linked == 0
    assert all(e.canonical_entity_id is None for e in _by_label(session).values())
    held = _by_label(session)["Williams, John"].id
    touching = session.scalars(
        select(PersonMatch).where((PersonMatch.entity_id == held) | (PersonMatch.canonical_entity_id == held))
    ).all()
    assert touching, "the model proposed nothing, so the hold is untested"
    assert {m.status for m in touching} == {"needs_review"}
    assert result.anchor.resolution.authority == 0


def _varlamovs() -> list[EntityDocument]:
    return [
        _wikidata("Alexander Varlamov", "Q2003374", *_dates("1801", "1848")),
        _wikidata("Alexander Varlamov", "Q4103887", *_dates("1904", "1990")),
    ]


def test_dates_from_another_lifetime_rule_an_item_out(session: Session) -> None:
    """Two Alexander Varlamovs a century apart: a record's dates tell them
    apart, so it is anchored to the one it fits rather than held back."""
    _ingest(session, *_varlamovs(), *_crowd())
    _ingest(session, person("Varlamov, Alexander", *_dates("1904", "1990")), name="other")
    result = dedupe_persons(session)

    assert (result.anchor.ambiguous, result.anchor.dated, result.anchor.linked) == (0, 1, 1)
    record = _by_label(session)["Varlamov, Alexander"]
    canonical = session.get(Entity, record.canonical_entity_id)
    assert canonical is not None
    assert {r.external_id for r in canonical.records} == {"Q4103887"}
    assert result.anchor.resolution.authority == 1


def test_a_record_every_item_is_ruled_out_of_names_none() -> None:
    items = [
        replace(_record("Alexander Varlamov", qid="Q2003374"), birth_years=frozenset({1801})),
        replace(_record("Alexander Varlamov", qid="Q4103887"), birth_years=frozenset({1904})),
    ]
    record = replace(_record("Varlamov, Alexander"), birth_years=frozenset({1950}))
    found = authority_candidates([*items, record])

    assert (found.ambiguous, found.pairs, found.unmatched, found.dated) == ({}, [], 1, 0)


def _bachs() -> list[EntityDocument]:
    """The composer, and the empty item Wikidata keeps under the same name."""
    return [
        _wikidata("Johann Sebastian Bach", "Q1339", *_dates("1685-03-31", "1750-07-28")),
        _wikidata("Johann Sebastian Bach", "Q638391"),
    ]


def test_sharing_both_years_with_one_item_chooses_it(session: Session) -> None:
    """An undated namesake can't be ruled out, but it must not hold back a
    record that lived exactly the other item's years."""
    _ingest(session, *_bachs(), *_crowd())
    _ingest(session, person("Bach, Johann Sebastian", *_dates("1685", "1750")), name="other")
    result = dedupe_persons(session)

    assert (result.anchor.ambiguous, result.anchor.dated, result.anchor.linked) == (0, 1, 1)
    record = _by_label(session)["Bach, Johann Sebastian"]
    canonical = session.get(Entity, record.canonical_entity_id)
    assert canonical is not None
    assert {r.external_id for r in canonical.records} == {"Q1339"}


def test_a_link_to_the_item_not_chosen_is_queued(session: Session) -> None:
    """A namesake born the same year, whose death Wikidata doesn't give, clears
    the auto threshold too. That link alone goes to review; the chosen item's
    stands."""
    _ingest(
        session,
        _wikidata("Zebulon Quillfeather", "Q1", *_dates("1685", "1750")),
        _wikidata("Zebulon Quillfeather", "Q2", *_dates("1685")),
        *_crowd(),
    )
    _ingest(session, person("Quillfeather, Zebulon", *_dates("1685", "1750")), name="other")
    dedupe_persons(session)

    record = _by_label(session)["Quillfeather, Zebulon"]
    status: dict[str, str] = {}
    for match in session.scalars(select(PersonMatch)):
        pair = {match.entity_id, match.canonical_entity_id}
        if record.id in pair:
            (other,) = pair - {record.id}
            item = session.get(Entity, other)
            assert item is not None
            status[item.dedup_key.rpartition("|")[2]] = match.status
            if item.dedup_key.endswith("|Q2"):
                assert match.score >= AUTO_THRESHOLD, "the namesake never linked, so nothing is tested"
    assert status == {"Q1": "auto_linked", "Q2": "needs_review"}


def test_an_item_left_over_does_not_refuse_another(session: Session) -> None:
    """Thomas Butler (1861-1915) is T. O'Brien Butler. His dates rule out one
    of the two items named Thomas Butler and leave the other only because it is
    undated, which must not cost him the item that does share his years."""
    _ingest(
        session,
        _wikidata("Thomas Quillfeather", "Q1", *_dates("1755", "1823")),
        _wikidata("Thomas Quillfeather", "Q2"),
        _wikidata("Thomas O'Brien Quillfeather", "Q3", *_dates("1861", "1915")),
        *_crowd(),
    )
    _ingest(session, person("Quillfeather, Thomas", *_dates("1861", "1915")), name="other")
    result = dedupe_persons(session)

    assert result.anchor.dated == 1
    record = _by_label(session)["Quillfeather, Thomas"]
    canonical = session.get(Entity, record.canonical_entity_id)
    assert canonical is not None
    assert {r.external_id for r in canonical.records} == {"Q3"}


def _lived(record: PersonRecord, born: int | None, died: int | None, *, backed: bool = True) -> PersonRecord:
    sources = frozenset({1} if backed else ())
    return replace(
        record,
        birth_year=born,
        death_year=died,
        birth_years=frozenset({born} if born else ()),
        death_years=frozenset({died} if died else ()),
        birth_sources=sources,
        death_sources=sources,
    )


@pytest.mark.parametrize(
    ("record", "namesake"),
    [
        pytest.param((1685, None, True), (None, None), id="only the birth year is shared"),
        pytest.param((1685, 1751, True), (None, None), id="the death year is one off"),
        pytest.param((1685, 1750, False), (None, None), id="only a low-trust source dates it"),
        pytest.param((1685, 1750, True), (1685, 1750), id="two items share both years"),
    ],
)
def test_weaker_agreement_leaves_the_name_ambiguous(
    record: tuple[int, int | None, bool], namesake: tuple[int | None, int | None]
) -> None:
    born, died, backed = record
    items = [
        _lived(_record("Johann Sebastian Bach", qid="Q1339"), 1685, 1750),
        _lived(_record("Johann Sebastian Bach", qid="Q638391"), *namesake),
    ]
    bach = _lived(_record("Bach, Johann Sebastian"), born, died, backed=backed)
    found = authority_candidates([*items, bach])

    assert found.ambiguous == {bach.entity_id: frozenset({"Q1339", "Q638391"})}
    assert (found.pairs, found.chosen) == ([], {})


def test_the_report_splits_authority_pairwise_and_unresolved(session: Session) -> None:
    _ingest(
        session,
        _wikidata("Pyotr Ilyich Tchaikovsky", "Q7315", *_dates("1840", "1893")),
        *_crowd(),
    )
    _ingest(
        session,
        person("Tchaikovsky, Pyotr Ilyich", *_dates("1840", "1893")),
        person("Bach, J.S.", *_dates("1685", "1750")),
        person("Bach, Johann Sebastian", *_dates("1685", "1750")),
        person("Sonnenfeld, Kurt"),
        name="other",
    )
    result = dedupe_persons(session)

    resolution = result.anchor.resolution
    # Tchaikovsky to his item; the Bachs to each other; Kurt and the 40 fillers to nobody
    assert (resolution.authority, resolution.pairwise, resolution.unresolved) == (1, 2, 41)
    # every record without a QID but Tchaikovsky: no item carries their names
    assert result.anchor.unmatched == len(load_records(session)) - 2


def _status_by_item(session: Session, label: str) -> dict[str, str]:
    """Each item the record called ``label`` was matched with, and how that was decided."""
    record = _by_label(session)[label]
    found: dict[str, str] = {}
    for match in session.scalars(select(PersonMatch)):
        pair = {match.entity_id, match.canonical_entity_id}
        if record.id in pair:
            (other,) = pair - {record.id}
            item = session.get(Entity, other)
            assert item is not None
            found[item.dedup_key.rpartition("|")[2]] = match.status
    return found


def test_the_only_item_of_the_name_is_confirmed_by_its_years_too(session: Session) -> None:
    """Amintore Galli is not held back by "Armintore Galli", an item for the same
    man under a misspelt name."""
    _ingest(
        session,
        _wikidata("Amintore Quillfeather", "Q1", *_dates("1845", "1919")),
        _wikidata("Armintore Quillfeather", "Q2", *_dates("1845", "1919")),
        *_crowd(),
    )
    _ingest(session, person("Quillfeather, Amintore", *_dates("1845", "1919")), name="other")
    dedupe_persons(session)
    assert _status_by_item(session, "Quillfeather, Amintore") == {"Q1": "auto_linked", "Q2": "needs_review"}


def test_a_shared_musicbrainz_id_picks_one_of_two_items_with_the_same_years(session: Session) -> None:
    """Wikidata has Franz Ries (1846-1932) twice; one carries the record's id."""
    dates, mbid = _dates("1846", "1932"), SourceClaim("musicbrainz_id", value="mb-1")
    _ingest(
        session,
        _wikidata("Franz Quillfeather", "Q1", *dates, mbid),
        _wikidata("Franz Quillfeather", "Q2", *dates),
        *_crowd(),
    )
    _ingest(session, person("Quillfeather, Franz", *dates, mbid), name="other")
    dedupe_persons(session)
    assert _status_by_item(session, "Quillfeather, Franz") == {"Q1": "auto_linked", "Q2": "needs_review"}


def test_a_shared_musicbrainz_id_does_not_outweigh_other_dates() -> None:
    item = replace(_record("Franz Quillfeather", qid="Q1"), musicbrainz_ids=frozenset({"mb-1"}))
    record = replace(_record("Franz Quillfeather"), musicbrainz_ids=frozenset({"mb-1"}))
    found = authority_candidates([item, record])
    assert found.chosen == {record.entity_id: "Q1"}
    found = authority_candidates([_lived(item, 1846, 1932), _lived(record, 1720, 1790)])
    assert found.chosen == {}
