"""What a person performed, read as evidence for which Wikidata musician they
are (:mod:`composer_warehouse.persons.performing`)."""

import uuid
from collections import Counter

import pytest
from composer_models import Concert, ConcertParticipant, Entity, PersonMatch, Recording, RecordingParticipant
from composer_schema import EntityDocument, SourceClaim
from composer_warehouse.persons import dedupe_persons, parse_name
from composer_warehouse.persons.corpus import PersonRecord
from composer_warehouse.persons.dedupe import CREDIT_SCORE
from composer_warehouse.persons.match import PersonScorer
from composer_warehouse.persons.performing import (
    CreditFit,
    Credits,
    Performing,
    load_performing,
    performer_names,
)
from composer_warehouse.testing import FakeSource, ingest_source, mention, person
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


def _recording(
    session: Session, who: Entity, released: str | None, role: str = "conductor", **kwargs: str
) -> None:
    recording = Recording(id=uuid.uuid4(), source_id=1, external_key=str(uuid.uuid4()), release_date=released)
    session.add(recording)
    session.flush()
    session.add(
        RecordingParticipant(recording_id=recording.id, role=role, name=who.label, entity_id=who.id, **kwargs)
    )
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
    assert result.anchor.performed == 0


def test_a_conductor_alive_at_every_concert_is_linked(session: Session) -> None:
    who = _load(session, _item("Colin Smith", "Q1", "conductor", "1927", "2013"))
    _concert(session, who, "1960-01-05")
    _concert(session, who, "2013-02-01")
    result = dedupe_persons(session)

    assert _linked_to(session, who) == "Q1"
    assert (result.anchor.performed, result.anchor.linked) == (1, 1)
    match = session.scalars(select(PersonMatch).where(PersonMatch.status == "auto_linked")).one()
    assert match.score == CREDIT_SCORE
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


def _player(label: str, qid: str, plays: str, born: str | None, died: str | None = None) -> EntityDocument:
    """An item as ``wikidata_performers`` fetches it: what it plays, no profession."""
    claims = [SourceClaim("performs_as", value=plays)]
    if born:
        claims.append(SourceClaim("born_on", value=born))
    if died:
        claims.append(SourceClaim("died_on", value=died))
    return person(label, *claims, external_id=qid, url=f"https://www.wikidata.org/wiki/{qid}")


def _load_players(session: Session, *items: EntityDocument) -> Entity:
    ingest_source(session, FakeSource(name="wikidata_performers", records=tuple(items)))
    return _load(session)


@pytest.mark.parametrize(
    ("plays", "credited"),
    [("oboe", "English horn"), ("bass", "tenor"), ("voice", "Bariton"), ("piano", "Klavier")],
)
def test_a_player_of_the_same_instrument_is_linked(session: Session, plays: str, credited: str) -> None:
    who = _load_players(session, _player("Colin Smith", "Q1", plays, "1927", "2013"))
    _concert(session, who, "1960-01-05", role="soloist", discipline=credited)
    result = dedupe_persons(session)
    assert _linked_to(session, who) == "Q1"
    assert result.anchor.performed == 1
    match = session.scalars(select(PersonMatch).where(PersonMatch.status == "auto_linked")).one()
    assert match.method == "authority+player+given:exact"


def test_a_player_of_another_instrument_is_not(session: Session) -> None:
    who = _load_players(session, _player("Colin Smith", "Q1", "violin", "1927", "2013"))
    _concert(session, who, "1960-01-05", role="soloist", discipline="piano")
    dedupe_persons(session)
    assert _linked_to(session, who) is None


@pytest.mark.parametrize(
    ("plays", "credit", "linked"),
    [
        pytest.param("cello", ("cello", 1990), True, id="the same instrument"),
        pytest.param("piano", ("cello", 1990), True, id="another instrument"),
        pytest.param("soprano", ("cello", 1990), False, id="a singer is not the cellist"),
        pytest.param("cello", ("bass", 1990), True, id="a bass may be an instrument"),
        pytest.param("cello", ("cello", 1950), False, id="before the item was born"),
    ],
)
def test_credits_hold_back_a_link_on_the_name_alone(
    session: Session, monkeypatch: pytest.MonkeyPatch, plays: str, credit: tuple[str, int], linked: bool
) -> None:
    """In the full corpus a rare name is enough for the model by itself."""
    monkeypatch.setattr(PersonScorer, "score", lambda *_: (0.999, "given:exact"))
    ingest_source(
        session,
        FakeSource(name="wikidata_performers", records=(_player("Ildikó Szabó", "Q1", plays, "1962"),)),
    )
    ingest_source(session, FakeSource(name="orchestra", records=(person("Szabó, Ildikó"),)))
    who = session.scalars(select(Entity).where(Entity.dedup_key == "ildiko szabo")).one()
    credited, year = credit
    _concert(session, who, f"{year}-01-05", role="soloist", discipline=credited)
    dedupe_persons(session)
    assert _linked_to(session, who) == ("Q1" if linked else None)
    match = session.scalars(select(PersonMatch).where(PersonMatch.method.startswith("authority"))).one()
    assert match.status == ("auto_linked" if linked else "needs_review")


def test_a_one_off_instrument_is_not_what_someone_plays(session: Session) -> None:
    who = _load_players(session, _player("Colin Smith", "Q1", "violin", "1927", "2013"))
    for year in range(1960, 1964):
        _concert(session, who, f"{year}-01-05", role="soloist", discipline="piano")
    _concert(session, who, "1964-01-05", role="soloist", discipline="violin")
    dedupe_persons(session)
    assert _linked_to(session, who) is None


def test_of_three_namesakes_the_only_trumpeter_is_chosen(session: Session) -> None:
    who = _load_players(
        session,
        _player("Colin Smith", "Q1", "piano", "1950"),
        _player("Colin Smith", "Q2", "trumpet", "1952"),
        _player("Colin Smith", "Q3", "voice", "1940"),
    )
    _concert(session, who, "1979-01-05", role="soloist", discipline="trumpet")
    result = dedupe_persons(session)
    assert _linked_to(session, who) == "Q2"
    assert result.anchor.ambiguous == 0


@pytest.mark.parametrize(("born", "item"), [("1927", "Q2"), ("1980", None)])
def test_recordings_pick_the_namesake_who_could_have_made_them(
    session: Session, born: str, item: str | None
) -> None:
    """Enough other people make the surname a rare one, which the model finds
    worth a review by itself."""
    crowd = [person(f"Anna Other{i}") for i in range(200)]
    records = (
        _player("Colin Smithson", "Q1", "piano", "1950"),
        _player("Colin Smithson", "Q2", "oboe", born),
    )
    ingest_source(session, FakeSource(name="wikidata_performers", records=records))
    ingest_source(session, FakeSource(name="label", records=(person("Colin Smithson"), *crowd)))
    who = session.scalars(select(Entity).where(Entity.dedup_key == "colin smithson")).one()
    _recording(session, who, "1970", role="performer", discipline="oboe")
    dedupe_persons(session)
    assert _linked_to(session, who) == item


@pytest.mark.parametrize("performs", [False, True])
def test_a_performers_name_does_not_hold_back_someone_who_only_composes(
    session: Session, performs: bool
) -> None:
    """The composer and a drummer share the name. Only a credited performer could be either."""
    composer = _item("Colin Smith", "Q1", "composer", "1927")
    ingest_source(
        session,
        FakeSource(name="wikidata_performers", records=(_player("Colin Smith", "Q2", "drums", "1960"),)),
    )
    who = _load(session, composer)
    if performs:
        _concert(session, who, "1990-01-05", role="soloist", discipline="violin")
    result = dedupe_persons(session)
    assert result.anchor.ambiguous == (1 if performs else 0)


def test_a_soloist_is_not_the_conductor_of_that_name(session: Session) -> None:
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
            Credits(conducted=1, conducted_years={1960}),
            None,
            None,
            CreditFit.PLAUSIBLE,
            id="item without a birth year",
        ),
        pytest.param(
            Credits(conducted=1, conducted_years={1960}),
            None,
            1950,
            CreditFit.NONE,
            id="conducted after an undated item died",
        ),
        pytest.param(
            Credits(conducted=1, conducted_years={1960}), 1927, None, CreditFit.DATED, id="still alive"
        ),
        pytest.param(
            Credits(conducted=1, other=1, conducted_years={1960}),
            1927,
            None,
            CreditFit.NONE,
            id="half a soloist",
        ),
        pytest.param(
            Credits(other=1, played=Counter(cello=1), played_years={1960}),
            1927,
            None,
            CreditFit.DATED,
            id="plays the same",
        ),
        pytest.param(
            Credits(other=1, played=Counter(cello=1), played_years={1920}),
            1927,
            None,
            CreditFit.NONE,
            id="played before they were born",
        ),
        pytest.param(
            Credits(other=1, played=Counter(cello=1)), 1927, None, CreditFit.PLAUSIBLE, id="undated player"
        ),
        pytest.param(Credits(other=1), 1927, None, CreditFit.NONE, id="no instrument known"),
    ],
)
def test_how_credits_fit_an_item(
    credits: Credits, born: int | None, died: int | None, fit: CreditFit
) -> None:
    record, item = _record(), _record()
    item = PersonRecord(
        entity_id=item.entity_id, label=item.label, name=item.name, birth_year=born, death_year=died
    )
    performing = Performing(
        {record.entity_id: credits}, frozenset({item.entity_id}), {item.entity_id: frozenset({"cello"})}
    )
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
    assert (found.conducted_years, found.release_years) == ({1960, 1961}, {1970})
    assert (found.played_years, found.played, found.instruments) == ({1962}, {"piano": 1}, {"piano"})
    item = session.scalars(select(Entity).where(Entity.dedup_key == "colin smith|Q1")).one()
    assert performing.conductors == {item.id}
    assert (performing.players, performing.only_perform) == ({}, frozenset())


def test_what_the_musicians_of_wikidata_do_is_read_from_both_sources(session: Session) -> None:
    ingest_source(
        session, FakeSource(name="wikidata", records=(_item("Colin Smith", "Q1", "conductor", "1927"),))
    )
    records = (_player("Colin Smith", "Q1", "piano", None), _player("Ann Lee", "Q2", "tenor", None))
    ingest_source(session, FakeSource(name="wikidata_performers", records=records))
    ingest_source(session, FakeSource(name="rco", records=(_player("Bo Ek", "Q3", "harp", None),)))
    performing = load_performing(session)
    ids = {
        entity.label: entity.id for entity in session.scalars(select(Entity).where(Entity.kind == "person"))
    }
    assert performing.players == {ids["Colin Smith"]: {"piano"}, ids["Ann Lee"]: {"voice"}}
    assert performing.only_perform == {ids["Ann Lee"]}  # a conductor who also plays is not only a player


def test_the_names_to_look_up_are_the_credited_people_without_an_item(session: Session) -> None:
    who = _load(session, _item("Ann Lee", "Q1", "conductor", "1927"), name="Smith, Colin")
    known = session.scalars(select(Entity).where(Entity.dedup_key == "ann lee|Q1")).one()
    ingest_source(session, FakeSource(records=(person("Moby"), person("Bo Ek"), person("Al Moe"))))
    others = {e.label: e for e in session.scalars(select(Entity).where(Entity.kind == "person"))}
    _concert(session, who, "1960-01-05")
    _concert(session, known, "1960-01-05")
    _concert(session, others["Al Moe"], "1960-01-05", role="ensemble")
    _recording(session, who, "1970")
    _recording(session, others["Bo Ek"], "1970", role="performer")
    _recording(session, others["Moby"], "1970", role="performer")
    assert performer_names(session) == ["Bo Ek", "Colin Smith"]
    dedupe_persons(session)  # being linked takes nobody off the list
    assert performer_names(session) == ["Bo Ek", "Colin Smith"]


def _composer(session: Session, *items: EntityDocument, record: EntityDocument | None = None) -> Entity:
    """Wikidata's ``items`` and a Colin Smith with one work to his name."""
    ingest_source(session, FakeSource(name="wikidata", records=items))
    crowd = [person(f"Smith, Filler{i}") for i in range(40)]
    works = (mention("Opaline Suite", "Smith, Colin", "w1"),)
    ingest_source(
        session, FakeSource(name="publisher", records=(record or person("Smith, Colin"), *works, *crowd))
    )
    return session.scalars(select(Entity).where(Entity.dedup_key == "colin smith")).one()


def test_the_only_composer_of_that_name_is_the_composer(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The model queues the name for review; that both compose settles it."""
    monkeypatch.setattr(PersonScorer, "score", lambda *_: (0.8, "given:exact"))
    who = _composer(session, _item("Colin Smith", "Q1", "composer", "1901"))
    dedupe_persons(session)
    assert _linked_to(session, who) == "Q1"
    methods = {m.method for m in session.scalars(select(PersonMatch)) if m.status == "auto_linked"}
    assert methods == {"authority+composer+given:exact"}


@pytest.mark.parametrize(
    ("profession", "score", "method"),
    [
        pytest.param("conductor", 0.8, "given:exact", id="the item is no composer"),
        pytest.param("composer", 0.4, "given:exact", id="the model doubts the name"),
        pytest.param("composer", 0.8, "given:exact+born:distant", id="the years differ"),
        pytest.param("composer", 0.8, "given:initials", id="the names are not equal"),
    ],
)
def test_composing_does_not_settle(
    session: Session, monkeypatch: pytest.MonkeyPatch, profession: str, score: float, method: str
) -> None:
    monkeypatch.setattr(PersonScorer, "score", lambda *_: (score, method))
    who = _composer(session, _item("Colin Smith", "Q1", profession, "1901"))
    dedupe_persons(session)
    assert _linked_to(session, who) is None


def test_an_empty_item_is_no_namesake_of_a_composer(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(PersonScorer, "score", lambda *_: (0.8, "given:exact"))
    blank = person("Colin Smith", external_id="Q2", url="https://www.wikidata.org/wiki/Q2")
    who = _composer(session, _item("Colin Smith", "Q1", "composer", "1901"), blank)
    dedupe_persons(session)
    assert _linked_to(session, who) == "Q1"


def test_the_birth_year_picks_one_of_two_composers(session: Session) -> None:
    who = _composer(
        session,
        _item("Colin Smith", "Q1", "composer", "1956"),
        _item("Colin Smith", "Q2", "composer", "1960"),
        record=person("Smith, Colin", SourceClaim("born_on", value="1956")),
    )
    assert dedupe_persons(session).anchor.dated == 1
    assert _linked_to(session, who) == "Q1"


def test_a_conductor_spelled_another_way_is_not_the_composer_spelled_the_same(session: Session) -> None:
    """Wladimir Jurowski conducts, so he is Vladimir, not his grandfather."""
    ingest_source(
        session,
        FakeSource(
            name="wikidata",
            records=(
                _item("Wladimir Smith", "Q1", "composer", "1915", "1972"),
                _item("Vladimir Smith", "Q2", "conductor", "1972"),
            ),
        ),
    )
    crowd = [person(f"Smith, Filler{i}") for i in range(40)]
    ingest_source(session, FakeSource(name="orchestra", records=(person("Smith, Wladimir"), *crowd)))
    who = session.scalars(select(Entity).where(Entity.dedup_key == "wladimir smith")).one()
    _concert(session, who, "2010-05-01")
    dedupe_persons(session)
    assert _linked_to(session, who) == "Q2"


def test_a_birth_year_a_few_years_off_does_not_outweigh_the_concerts(session: Session) -> None:
    ingest_source(
        session, FakeSource(name="wikidata", records=(_item("Colin Smith", "Q1", "conductor", "1934"),))
    )
    record = person("Smith, Colin", SourceClaim("born_on", value="1929"))
    crowd = [person(f"Smith, Filler{i}") for i in range(40)]
    ingest_source(session, FakeSource(name="orchestra", records=(record, *crowd)))
    who = session.scalars(select(Entity).where(Entity.dedup_key == "colin smith")).one()
    _concert(session, who, "1975-05-01")
    dedupe_persons(session)
    assert _linked_to(session, who) == "Q1"
