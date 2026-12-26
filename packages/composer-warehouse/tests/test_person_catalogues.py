"""Catalogue evidence in the person dedupe (#362): two entities holding the same
number in one composer's catalogue are linked, conservatively."""

import uuid

from composer_models import Entity, PersonMatch, Work
from composer_schema import SourceClaim
from composer_warehouse.persons import dedupe_persons, parse_name, reset_person_links
from composer_warehouse.persons.catalogues import catalogue_links, compatible
from composer_warehouse.persons.corpus import PersonRecord, printed_name
from composer_warehouse.testing import FakeSource, ingest_source, mention, person
from composer_warehouse.works.merge import merge_works
from sqlalchemy import select
from sqlalchemy.orm import Session

WOLFGANG = "Mozart, Wolfgang Amadeus"
LEOPOLD = "Mozart, Leopold"


def _ingest(session: Session, *records: object) -> None:
    filler = [person(f"Smith, Filler{i}") for i in range(40)]
    ingest_source(session, FakeSource(records=(*records, *filler)))  # pyright: ignore[reportArgumentType]


def _canonical(session: Session) -> dict[str, str | None]:
    people = {e.id: e for e in session.scalars(select(Entity).where(Entity.kind == "person"))}
    return {
        printed_name(e): (printed_name(people[e.canonical_entity_id]) if e.canonical_entity_id else None)
        for e in people.values()
        if not printed_name(e).startswith("Smith")
    }


def _symphonies(composer: str, *numbers: int) -> list[object]:
    return [mention(f"Symphony KV {n}", composer, f"{composer}:{n}") for n in numbers]


def test_a_surname_only_entity_links_to_the_composer_whose_numbers_it_holds(session: Session) -> None:
    _ingest(session, *_symphonies(WOLFGANG, 550, 551), *_symphonies("Mozart", 550))
    result = dedupe_persons(session)

    assert (result.auto, result.catalogue) == (1, 1)
    assert _canonical(session)["Mozart"] == WOLFGANG
    match = session.scalars(select(PersonMatch)).one()
    assert (match.status, match.method) == ("auto_linked", "shared_catalogue:1")
    assert dedupe_persons(session).catalogue == 0  # decided once


def test_the_link_survives_the_works_merge_it_causes(session: Session) -> None:
    """The link folds the surname-only entity's works into the composer's
    (``merge_works``), so the work no longer names "Mozart". The mention still
    does, and that is what holds the number: a ``--reset`` must make the same
    link again, not lose it to the merge the first link caused."""
    _ingest(session, *_symphonies(WOLFGANG, 550, 551), *_symphonies("Mozart", 550))
    dedupe_persons(session)
    assert _canonical(session)["Mozart"] == WOLFGANG

    merge_works(session)
    mozart = session.scalars(select(Entity).where(Entity.label == "Mozart")).one()
    assert session.scalars(select(Work).where(Work.composer_entity_id == mozart.id)).all() == [], (
        "the merge left the work with Mozart, so the regression is untested"
    )

    reset_person_links(session)
    result = dedupe_persons(session)
    assert result.catalogue == 1
    assert _canonical(session)["Mozart"] == WOLFGANG


def test_conflicting_given_names_are_two_people_whatever_they_share(session: Session) -> None:
    # Leopold "holding" a Köchel number is a misattribution, not his son.
    _ingest(session, *_symphonies(WOLFGANG, 550), *_symphonies(LEOPOLD, 550))
    assert dedupe_persons(session).catalogue == 0
    assert _canonical(session)[LEOPOLD] is None


def test_different_surnames_are_never_linked(session: Session) -> None:
    _ingest(session, *_symphonies(WOLFGANG, 550), *_symphonies("Hummel, Johann Nepomuk", 550))
    assert dedupe_persons(session).catalogue == 0


def test_a_surname_only_entity_between_two_rivals_links_to_neither(session: Session) -> None:
    _ingest(
        session,
        *_symphonies(WOLFGANG, 550, 551),
        *_symphonies(LEOPOLD, 552),
        *_symphonies("Mozart", 550, 552),
    )
    assert dedupe_persons(session).catalogue == 0
    assert set(_canonical(session).values()) == {None}


def test_a_dominant_partner_wins_over_a_weak_rival(session: Session) -> None:
    _ingest(
        session,
        *_symphonies(WOLFGANG, 550, 551, 543),
        *_symphonies(LEOPOLD, 552),
        *_symphonies("Mozart", 550, 551, 543, 552),
    )
    assert dedupe_persons(session).catalogue == 1
    assert _canonical(session) == {WOLFGANG: None, LEOPOLD: None, "Mozart": WOLFGANG}


def test_years_a_generation_apart_are_never_linked(session: Session) -> None:
    _ingest(
        session,
        person("Bach", SourceClaim("born_on", value="1735")),
        person("Bach, Johann Sebastian", SourceClaim("born_on", value="1685")),
        mention("Prelude BWV 846", "Bach", "b1"),
        mention("Prelude in C major, BWV 846", "Bach, Johann Sebastian", "b2"),
    )
    assert dedupe_persons(session).catalogue == 0


def test_a_number_every_composer_restarts_is_no_evidence(session: Session) -> None:
    _ingest(
        session,
        mention("Variations in C minor, WoO 80", "Beethoven", "a1"),
        mention("Thirty-two Variations, WoO 80", "Beethoven, Ludwig van", "a2"),
    )
    assert dedupe_persons(session).catalogue == 0


def test_a_pair_queued_for_review_is_upgraded_by_a_shared_number(session: Session) -> None:
    born = SourceClaim("born_on", value="1732")
    _ingest(
        session,
        person("Haydn", born),
        person("Haydn, Joseph", born),
        mention("Symphony No. 94, Hob. I:94", "Haydn", "h1"),
        mention("Symphony No. 94 in G major, Hob. I:94", "Haydn, Joseph", "h2"),
    )
    result = dedupe_persons(session)

    assert (result.auto, result.review, result.catalogue) == (1, 0, 1)
    match = session.scalars(select(PersonMatch)).one()
    assert (match.status, match.method) == ("auto_linked", "shared_catalogue:1")
    assert _canonical(session)["Haydn"] == "Haydn, Joseph"


def _record(label: str, born: int | None = None) -> PersonRecord:
    return PersonRecord(entity_id=uuid.uuid4(), label=label, name=parse_name(label), birth_year=born)


def test_compatible_weighs_every_pair_across_two_clusters() -> None:
    haydn = [_record("Joseph Haydn"), _record("Haydn, Franz Joseph", 1732)]
    assert compatible([_record("Haydn")], haydn)
    assert not compatible([_record("Haydn, Michael")], haydn)
    assert not compatible([_record("Haydn", 1737)], haydn)
    assert not compatible([_record("Hoffstetter, Roman")], haydn)


def test_links_join_the_biggest_holders_and_respect_cannot_links() -> None:
    wolfgang, alias, short = _record(WOLFGANG), _record("W. A. Mozart"), _record("Mozart")
    keys = {
        wolfgang.entity_id: {("KV", "550"), ("KV", "551")},
        alias.entity_id: {("KV", "1")},
        short.entity_id: {("KV", "550")},
    }
    records = [wolfgang, alias, short]
    [(a, b, shared)] = catalogue_links(records, keys)
    assert ({a, b}, shared) == ({wolfgang.entity_id, short.entity_id}, 1)
    assert catalogue_links(records, keys, cannot_link=[(short.entity_id, wolfgang.entity_id)]) == []


def test_a_title_nobody_else_has_links_a_surname_only_entity(session: Session) -> None:
    _ingest(
        session,
        mention("O pastor animarum", "Bingen", "h1"),
        mention("O pastor animarum", "Bingen, Hildegard von", "h2"),
    )
    result = dedupe_persons(session)

    assert (result.catalogue, result.titles) == (1, 1)
    match = session.scalars(select(PersonMatch).where(PersonMatch.status == "auto_linked")).one()
    assert match.method == "shared_title:1"
    assert _canonical(session)["Bingen"] == "Bingen, Hildegard von"


def test_a_title_many_composers_have_is_no_evidence(session: Session) -> None:
    others = [mention("Ave Maria", f"Quill{i}, Anna", f"q{i}") for i in range(3)]
    _ingest(
        session,
        mention("Ave Maria", "Bingen", "h1"),
        mention("Ave Maria", "Bingen, Hildegard von", "h2"),
        *others,
    )
    assert dedupe_persons(session).titles == 0


def test_a_shared_title_does_not_join_two_given_names(session: Session) -> None:
    _ingest(
        session,
        mention("Missa La Stella", "Scarlatti, Domenico", "s1"),
        mention("Missa La Stella", "Scarlatti, Francesco", "s2"),
    )
    assert dedupe_persons(session).titles == 0


def test_two_spellings_of_a_given_name_are_compatible() -> None:
    assert compatible([_record("Wölfl, Joseph")], [_record("Wölfl, Josef")])


def test_two_authority_items_are_not_compatible() -> None:
    ours, theirs = _record("Bach, Johann Sebastian"), _record("Bach, Johann Sebastian")
    ours.wikidata_ids, theirs.wikidata_ids = frozenset({"Q1339"}), frozenset({"Q76428"})
    assert not compatible([ours], [theirs])
