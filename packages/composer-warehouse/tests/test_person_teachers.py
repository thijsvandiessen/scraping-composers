"""Shared teachers and pupils in the person dedupe (#518): a record and the Wikidata
item of its name that taught the same pupil, or had the same teacher, are one person."""

import pytest
from composer_models import Entity, PersonMatch
from composer_schema import EntityDocument, SourceClaim
from composer_warehouse.persons import DedupeResult, dedupe_persons, reset_person_links
from composer_warehouse.testing import FakeSource, ingest_source, person
from sqlalchemy import select
from sqlalchemy.orm import Session

# A common surname, so that the name alone stays under the auto threshold.
NAME = "Arthur Smith"


def _taught(pupil: str, qid: str | None = None) -> SourceClaim:
    return SourceClaim("teacher_of", "person", pupil, object_wikidata_id=qid)


def _studied_with(teacher: str, qid: str | None = None) -> SourceClaim:
    return SourceClaim("student_of", "person", teacher, object_wikidata_id=qid)


def _born(year: str) -> SourceClaim:
    return SourceClaim("born_on", value=year)


def _item(label: str, qid: str, *claims: SourceClaim) -> EntityDocument:
    return person(label, *claims, external_id=qid, url=f"https://www.wikidata.org/wiki/{qid}")


def _dedupe(session: Session, wikidata: list[EntityDocument], *records: EntityDocument) -> DedupeResult:
    """Load the items from one source and the records from another, then dedupe."""
    crowd = [person(f"Filler{i} Smith") for i in range(40)]
    ingest_source(session, FakeSource(name="items", records=(*wikidata, *crowd)))
    ingest_source(session, FakeSource(name="genealogy", records=records))
    return dedupe_persons(session)


def _linked_to(session: Session, name: str = NAME) -> str | None:
    """The QID of the item the record called ``name`` is linked to."""
    people = {e.id: e for e in session.scalars(select(Entity).where(Entity.kind == "person"))}
    (record,) = (e for e in people.values() if e.label == name and "|" not in e.dedup_key)
    if record.canonical_entity_id is None:
        return None
    return people[record.canonical_entity_id].dedup_key.rpartition("|")[2]


def _methods(session: Session) -> set[str | None]:
    return set(session.scalars(select(PersonMatch.method).where(PersonMatch.status == "auto_linked")))


def _pair(session: Session) -> PersonMatch:
    """The decision on the record and the one item of its name."""
    ids = select(Entity.id).where(Entity.label == NAME)
    return session.scalars(
        select(PersonMatch).where(PersonMatch.entity_id.in_(ids), PersonMatch.canonical_entity_id.in_(ids))
    ).one()


def test_the_name_alone_links_nothing(session: Session) -> None:
    _dedupe(session, [_item(NAME, "Q1", _taught("Katherine Bacon"))], person(NAME))
    assert _linked_to(session) is None


def test_a_shared_pupil_links_the_record_to_the_item(session: Session) -> None:
    result = _dedupe(
        session,
        [_item(NAME, "Q1", _taught("Katherine Bacon"))],
        person(NAME, _taught("Katherine Bacon")),
    )
    assert _linked_to(session) == "Q1"
    assert (_pair(session).status, _pair(session).method) == ("auto_linked", "shared_teacher:1")
    assert (result.auto, result.review) == (1, 0)
    assert dedupe_persons(session).auto == 0  # decided once


def test_a_pair_queued_for_review_is_upgraded(session: Session) -> None:
    item, record = [_born("1881")], [_born("1879")]
    _dedupe(session, [_item(NAME, "Q1", *item)], person(NAME, *record))
    assert _pair(session).status == "needs_review", "the pair was never queued, so nothing is tested"

    taught = _taught("Katherine Bacon")
    ingest_source(session, FakeSource(name="items", records=(_item(NAME, "Q1", *item, taught),)))
    ingest_source(session, FakeSource(name="genealogy", records=(person(NAME, *record, taught),)))
    reset_person_links(session)
    result = dedupe_persons(session)
    assert (_pair(session).status, _pair(session).method) == ("auto_linked", "shared_teacher:1")
    assert (result.auto, result.review) == (1, 0)
    assert (result.anchor.linked, result.anchor.queued) == (1, 0)


def test_either_side_of_the_relation_may_state_it(session: Session) -> None:
    """One source says who he studied with, the other lists the teacher's pupils."""
    _dedupe(
        session,
        [_item(NAME, "Q1", _studied_with("Tobias Matthay"))],
        person("Tobias Matthay", _taught(NAME)),
    )
    assert _linked_to(session) == "Q1"


def test_the_teacher_may_be_known_by_a_record_and_an_item(session: Session) -> None:
    """The two name different entities for the teacher, already linked by his dates."""
    dates = (_born("1858"), SourceClaim("died_on", value="1945"))
    _dedupe(
        session,
        [
            _item("Tobias Matthay", "Q2", *dates),
            _item(NAME, "Q1", _studied_with("Tobias Matthay", "Q2")),
        ],
        person("Tobias Matthay", *dates),
        person(NAME, _studied_with("Tobias Matthay")),
    )
    assert _linked_to(session, "Tobias Matthay") == "Q2"
    assert _linked_to(session) == "Q1"


def test_a_teacher_of_one_is_no_pupil_of_the_other(session: Session) -> None:
    _dedupe(
        session,
        [_item(NAME, "Q1", _studied_with("Katherine Bacon"))],
        person(NAME, _taught("Katherine Bacon")),
    )
    assert _linked_to(session) is None


def test_a_shared_teacher_picks_one_of_two_items_of_the_name(session: Session) -> None:
    _dedupe(
        session,
        [_item(NAME, "Q1", _taught("Katherine Bacon")), _item(NAME, "Q2", _taught("Someone Else"))],
        person(NAME, _taught("Katherine Bacon")),
    )
    assert _linked_to(session) == "Q1"


@pytest.mark.parametrize(
    ("items", "record"),
    [
        # both items of the name taught her
        (
            [_item(NAME, "Q1", _taught("Katherine Bacon")), _item(NAME, "Q2", _taught("Katherine Bacon"))],
            person(NAME, _taught("Katherine Bacon")),
        ),
        # the years are a generation apart
        (
            [_item(NAME, "Q1", _taught("Katherine Bacon"), _born("1850"))],
            person(NAME, _taught("Katherine Bacon"), _born("1881")),
        ),
        # a brother who taught her too
        ([_item("Albert Smith", "Q1", _taught("Katherine Bacon"))], person(NAME, _taught("Katherine Bacon"))),
    ],
    ids=["two items", "other years", "other name"],
)
def test_a_shared_pupil_is_not_enough(
    session: Session, items: list[EntityDocument], record: EntityDocument
) -> None:
    _dedupe(session, items, record)
    assert _linked_to(session) is None
    assert not any((method or "").startswith("shared_teacher") for method in _methods(session))


def test_a_rejected_pair_stays_apart(session: Session) -> None:
    taught = _taught("Katherine Bacon")
    _dedupe(session, [_item(NAME, "Q1", taught)], person(NAME, taught))
    _pair(session).status = "rejected"
    dedupe_persons(session)
    assert _pair(session).status == "rejected"
    assert _linked_to(session) is None
