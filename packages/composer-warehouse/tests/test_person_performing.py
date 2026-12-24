"""What a person conducted, read as evidence for which Wikidata conductor they
are (:mod:`composer_warehouse.persons.performing`)."""

import uuid

import pytest
from composer_models import Concert, ConcertParticipant, Entity, PersonMatch, Recording, RecordingParticipant
from composer_schema import EntityDocument, SourceClaim
from composer_warehouse.persons import dedupe_persons, parse_name
from composer_warehouse.persons.corpus import PersonRecord
from composer_warehouse.persons.dedupe import CONDUCTOR_SCORE
from composer_warehouse.persons.performing import CreditFit, Credits, Performing, load_performing
from composer_warehouse.testing import FakeSource, ingest_source, person
from sqlalchemy import select
from sqlalchemy.orm import Session


def _item(label: str, qid: str, profession: str, born: str | None, died: str | None = None) -> EntityDocument:
    claims = [SourceClaim("has_profession", object_kind="profession", object_label=profession)]
    if born:
        claims.append(SourceClaim("born_on", value=born))
    if died:
        claims.append(SourceClaim("died_on", value=died))
    return person(label, *claims, external_id=qid, url=f"https://www.wikidata.org/wiki/{qid}")


def _load(session: Session, *items: EntityDocument, name: str = "Smith, Colin") -> Entity:
    """Wikidata's ``items`` and an undated orchestra credit called ``name``.

    The crowd of Smiths makes the surname common, so the name alone leaves the
    pair short of the auto threshold.
    """
    ingest_source(session, FakeSource(name="wikidata", records=tuple(items)))
    crowd = [person(f"Smith, Filler{i}") for i in range(40)]
    ingest_source(session, FakeSource(name="orchestra", records=(person(name), *crowd)))
    return session.scalars(select(Entity).where(Entity.dedup_key == "colin smith")).one()


def _concert(session: Session, who: Entity, date: str | None, role: str = "conductor", **kwargs: str) -> None:
    concert = Concert(id=uuid.uuid4(), source_id=1, external_key=str(uuid.uuid4()), date=date)
    session.add(concert)
    session.flush()
    session.add(
        ConcertParticipant(concert_id=concert.id, role=role, name=who.label, entity_id=who.id, **kwargs)
    )
    session.commit()


def _recording(session: Session, who: Entity, released: str | None, role: str = "conductor") -> None:
    recording = Recording(id=uuid.uuid4(), source_id=1, external_key=str(uuid.uuid4()), release_date=released)
    session.add(recording)
    session.flush()
    session.add(RecordingParticipant(recording_id=recording.id, role=role, name=who.label, entity_id=who.id))
    session.commit()


def _linked_to(session: Session, who: Entity) -> str | None:
    session.refresh(who)
    canonical = session.get(Entity, who.canonical_entity_id) if who.canonical_entity_id else None
    return canonical.dedup_key.rpartition("|")[2] if canonical else None


def test_the_name_alone_is_not_enough(session: Session) -> None:
    """The case the other tests add evidence to."""
    who = _load(session, _item("Colin Smith", "Q1", "conductor", "1927", "2013"))
    result = dedupe_persons(session)
    assert _linked_to(session, who) is None
    assert result.anchor.conductor == 0


def test_a_conductor_alive_at_every_concert_is_linked(session: Session) -> None:
    who = _load(session, _item("Colin Smith", "Q1", "conductor", "1927", "2013"))
    _concert(session, who, "1960-01-05")
    _concert(session, who, "2013-02-01")
    result = dedupe_persons(session)

    assert _linked_to(session, who) == "Q1"
    assert (result.anchor.conductor, result.anchor.linked) == (1, 1)
    match = session.scalars(select(PersonMatch).where(PersonMatch.status == "auto_linked")).one()
    assert match.score == CONDUCTOR_SCORE
    assert match.method == "authority+conductor+given:exact"


@pytest.mark.parametrize("date", ["1935-01-05", "2014-01-05"])
def test_one_concert_outside_the_items_life_leaves_the_pair_alone(session: Session, date: str) -> None:
    who = _load(session, _item("Colin Smith", "Q1", "conductor", "1927", "2013"))
    _concert(session, who, "1960-01-05")
    _concert(session, who, date)
    dedupe_persons(session)
    assert _linked_to(session, who) is None


def test_a_composer_who_shares_the_name_is_not_the_conductor(session: Session) -> None:
    who = _load(session, _item("Colin Smith", "Q1", "composer", "1927", "2013"))
    _concert(session, who, "1960-01-05")
    dedupe_persons(session)
    assert _linked_to(session, who) is None


def test_a_soloist_is_left_to_the_name(session: Session) -> None:
    who = _load(session, _item("Colin Smith", "Q1", "conductor", "1927", "2013"))
    _concert(session, who, "1960-01-05")
    _concert(session, who, "1961-01-05", role="soloist", discipline="violin")
    dedupe_persons(session)
    assert _linked_to(session, who) is None


def test_of_two_namesakes_the_only_conductor_is_chosen(session: Session) -> None:
    who = _load(
        session,
        _item("Colin Smith", "Q1", "composer", "1930"),
        _item("Colin Smith", "Q2", "conductor", "1927", "2013"),
    )
    _concert(session, who, "1960-01-05")
    result = dedupe_persons(session)
    assert _linked_to(session, who) == "Q2"
    assert (result.anchor.ambiguous, result.anchor.dated) == (0, 0)


def test_two_conductors_of_one_name_stay_a_guess(session: Session) -> None:
    """Even though only one of them was alive: the other could be misdated."""
    who = _load(
        session,
        _item("Colin Smith", "Q1", "conductor", "1955"),
        _item("Colin Smith", "Q2", "conductor", "1927", "2013"),
    )
    _concert(session, who, "1960-01-05")
    result = dedupe_persons(session)
    assert _linked_to(session, who) is None
    assert result.anchor.ambiguous == 1


def _record() -> PersonRecord:
    return PersonRecord(entity_id=uuid.uuid4(), label="Colin Smith", name=parse_name("Colin Smith"))


@pytest.mark.parametrize(
    ("credits", "born", "died", "fit"),
    [
        pytest.param(Credits(conducted=1), 1927, None, CreditFit.PLAUSIBLE, id="undated recordings"),
        pytest.param(
            Credits(conducted=1, release_years={2020}), 1927, 1990, CreditFit.PLAUSIBLE, id="a reissue"
        ),
        pytest.param(
            Credits(conducted=1, release_years={1930}), 1927, 1990, CreditFit.NONE, id="released too early"
        ),
        pytest.param(Credits(conducted=1), 1820, 1880, CreditFit.NONE, id="died before recording began"),
        pytest.param(
            Credits(conducted=1, concert_years={1960}),
            None,
            None,
            CreditFit.NONE,
            id="item without a birth year",
        ),
        pytest.param(
            Credits(conducted=1, concert_years={1960}), 1927, None, CreditFit.DATED, id="still alive"
        ),
        pytest.param(
            Credits(conducted=1, other=1, concert_years={1960}),
            1927,
            None,
            CreditFit.NONE,
            id="half a soloist",
        ),
    ],
)
def test_how_credits_fit_an_item(
    credits: Credits, born: int | None, died: int | None, fit: CreditFit
) -> None:
    record, item = _record(), _record()
    item = PersonRecord(
        entity_id=item.entity_id, label=item.label, name=item.name, birth_year=born, death_year=died
    )
    performing = Performing({record.entity_id: credits}, frozenset({item.entity_id}))
    assert performing.fit(record, item) is fit


def test_credits_are_read_from_concerts_and_recordings(session: Session) -> None:
    who = _load(session, _item("Colin Smith", "Q1", "conductor", "1927"))
    _concert(session, who, "1960-01-05")
    _concert(session, who, None)
    _concert(session, who, "1961-01-05", role="soloist", discipline="Conductor")
    _concert(session, who, "1962-01-05", role="soloist", discipline="piano")
    _concert(session, who, "1963-01-05", role="ensemble")
    _recording(session, who, "1970")
    _recording(session, who, "unknown", role="performer")
    performing = load_performing(session)

    found = performing.credits[who.id]
    assert (found.conducted, found.other) == (4, 2)
    assert (found.concert_years, found.release_years) == ({1960, 1961}, {1970})
    item = session.scalars(select(Entity).where(Entity.dedup_key == "colin smith|Q1")).one()
    assert performing.conductors == {item.id}
