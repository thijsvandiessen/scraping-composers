"""Performance credits filed under someone who can't have earned them
(:mod:`composer_warehouse.persons.namesakes`)."""

from collections import Counter

import pytest
from composer_models import ConcertParticipant, Entity, PersonMatch, RecordingParticipant
from composer_schema import SourceClaim, WorkMentionDocument
from composer_warehouse.concerts import derive_concerts
from composer_warehouse.credits import derive_credits
from composer_warehouse.persons import dedupe_persons
from composer_warehouse.persons.namesakes import NAMESAKE_SUFFIX
from composer_warehouse.persons.performing import Credits, is_a_namesakes
from composer_warehouse.testing import FakeSource, ingest_source, perf_mention, person
from sqlalchemy import select
from sqlalchemy.orm import Session

NAME = "Joseph Schuster"
KEY = "joseph schuster"


def _concert(number: int, date: str, discipline: str | None = "cello") -> WorkMentionDocument:
    soloist = {"name": NAME, "discipline": discipline}
    raw = {"concert_id": str(number), "date": date, "conductors": [], "soloists": [soloist]}
    return perf_mention(f"perf:{number}", "Cello Concerto", "Dvořák, Antonín", raw)


def _load(session: Session, *concerts: WorkMentionDocument) -> None:
    """A dated composer called Joseph Schuster, and ``concerts`` by someone of his name."""
    dates = (SourceClaim("born_on", value="1748"), SourceClaim("died_on", value="1812"))
    ingest_source(session, FakeSource(name="library", records=(person("Schuster, Joseph", *dates),)))
    ingest_source(session, FakeSource(name="berlinphil", records=(*concerts, person(NAME))))


def _credited(session: Session) -> list[str | None]:
    """The key of the person each concert credits."""
    return list(
        session.scalars(
            select(Entity.dedup_key)
            .join(ConcertParticipant, ConcertParticipant.entity_id == Entity.id)
            .where(ConcertParticipant.role == "soloist")
        )
    )


def _item(qid: str, *claims: SourceClaim) -> FakeSource:
    source = "wikidata_performers" if any(c.predicate == "performs_as" for c in claims) else "wikidata"
    url = f"https://www.wikidata.org/wiki/{qid}"
    return FakeSource(name=source, records=(person(NAME, *claims, external_id=qid, url=url),))


def test_concerts_from_another_lifetime_go_to_a_namesake(session: Session) -> None:
    _load(session, _concert(1, "1936-01-05"), _concert(2, "1962-01-05"))
    derive_concerts(session)
    assert _credited(session) == [KEY + NAMESAKE_SUFFIX] * 2
    namesake = session.scalars(select(Entity).where(Entity.dedup_key == KEY + NAMESAKE_SUFFIX)).one()
    assert (namesake.label, namesake.surname) == ("Joseph Schuster", "Schuster")


def test_deriving_again_gives_the_same(session: Session) -> None:
    _load(session, _concert(1, "1936-01-05"))
    derive_credits(session)
    derive_credits(session)
    assert _credited(session) == [KEY + NAMESAKE_SUFFIX]
    assert len(session.scalars(select(Entity).where(Entity.dedup_key.startswith(KEY))).all()) == 2


def test_a_misdated_concert_stays(session: Session) -> None:
    _load(session, _concert(1, "1790-01-05"), _concert(2, "1936-01-05"))
    derive_concerts(session)
    assert _credited(session) == [KEY, KEY]


def test_each_of_the_two_is_linked_to_their_own_item(session: Session) -> None:
    _load(session, _concert(1, "1936-01-05"), _concert(2, "1962-01-05"))
    composer = SourceClaim("has_profession", object_kind="profession", object_label="composer")
    ingest_source(
        session,
        _item("Q1", composer, SourceClaim("born_on", value="1748"), SourceClaim("died_on", value="1812")),
    )
    ingest_source(
        session,
        _item(
            "Q2",
            SourceClaim("performs_as", value="cello"),
            SourceClaim("born_on", value="1903"),
            SourceClaim("died_on", value="1969"),
        ),
    )
    derive_credits(session)
    dedupe_persons(session)

    canonical = {
        entity.dedup_key: session.get_one(Entity, entity.canonical_entity_id).dedup_key
        for entity in session.scalars(select(Entity).where(Entity.canonical_entity_id.is_not(None)))
    }
    assert canonical == {KEY: f"{KEY}|Q1", KEY + NAMESAKE_SUFFIX: f"{KEY}|Q2"}


def test_the_two_are_never_linked_to_each_other(session: Session) -> None:
    _load(session, _concert(1, "1936-01-05"))
    derive_credits(session)
    dedupe_persons(session)
    assert session.scalars(select(PersonMatch)).all() == []
    assert session.scalars(select(Entity).where(Entity.canonical_entity_id.is_not(None))).all() == []


def test_recordings_move_along_with_the_concerts(session: Session) -> None:
    release = {
        "_kind": "recording",
        "record_key": "r1",
        "record_title": "Cello Recital",
        "artists": [{"name": NAME, "role": "soloist", "discipline": "cello"}],
    }
    _load(session, _concert(1, "1936-01-05"))
    records = (perf_mention("rec:1", "Cello Sonata", "Chopin, Frédéric", release),)
    ingest_source(session, FakeSource(name="label", records=records))
    derive_credits(session)
    credited = session.scalars(
        select(Entity.dedup_key).join(RecordingParticipant, RecordingParticipant.entity_id == Entity.id)
    ).all()
    assert credited == [KEY + NAMESAKE_SUFFIX]


@pytest.mark.parametrize(
    ("credits", "works", "expected"),
    [
        pytest.param(Credits(named_concerts=Counter({1936: 1})), 9, True, id="concert after death"),
        pytest.param(Credits(named_concerts=Counter({1755: 1})), 9, True, id="concert at seven"),
        pytest.param(Credits(named_concerts=Counter({1815: 1})), 0, False, id="just after death"),
        pytest.param(Credits(named_concerts=Counter({1790: 1, 1936: 1})), 0, False, id="half of them"),
        pytest.param(Credits(bare_concerts=Counter({1936: 1})), 0, True, id="credit without an instrument"),
        pytest.param(Credits(bare_concerts=Counter({1936: 1})), 1, False, id="a composer on the programme"),
        pytest.param(Credits(named_recordings=2), 1, True, id="recorded before there were recordings"),
        pytest.param(Credits(named_recordings=2), 2, False, id="recordings of a composer"),
        pytest.param(Credits(), 0, False, id="nothing dated"),
    ],
)
def test_when_credits_are_a_namesakes(credits: Credits, works: int, expected: bool) -> None:
    assert is_a_namesakes(credits, {1748}, {1812}, works) is expected


def test_of_disputed_dates_the_ones_that_allow_most_count() -> None:
    credits = Credits(named_concerts=Counter({1960: 1}))
    assert is_a_namesakes(credits, {1955}, set(), 0)
    assert not is_a_namesakes(credits, {1955, 1920}, set(), 0)
    assert not is_a_namesakes(credits, set(), {1950, 1980}, 0)
    assert not is_a_namesakes(credits, set(), set(), 0)
