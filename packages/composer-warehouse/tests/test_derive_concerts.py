"""Tests for the silver concert-derivation pass."""

from composer_models import ComposerProgramme, Concert, ConcertParticipant, ConcertWork, Entity, Source
from composer_models.normalize import event_uuid
from composer_schema import SourceClaim
from composer_warehouse.concerts import derive_concerts
from composer_warehouse.concerts.payloads import concert_fields
from composer_warehouse.testing import FakeSource, ensemble, ingest_source, perf_mention, person
from sqlalchemy import func, select
from sqlalchemy.orm import Session


def _seed_performances(session: Session) -> None:
    """Performance payloads in each source's real shape."""
    concertgebouw = FakeSource(
        records=(
            perf_mention(
                "perf:0",
                "Symfonie nr. 5",
                "Beethoven, Ludwig van",
                {"date": "30-06-1929", "city": "Amsterdam", "conductor": "Beinum, Eduard van"},
            ),
            perf_mention(
                "perf:1",
                "Egmont Ouverture",
                "Beethoven, Ludwig van",
                {"date": "30-06-1929", "city": "Amsterdam", "conductor": "Beinum, Eduard van"},
            ),
            perf_mention(
                "perf:2",
                "Vioolconcert",
                "Beethoven, Ludwig van",
                {"date": "01-07-1929", "city": "Amsterdam", "conductor": "Mengelberg, Willem"},
            ),
            person("Beinum, Eduard van", external_id="cg:beinum"),
            person("Mengelberg, Willem", external_id="cg:mengelberg"),
        ),
        name="concertgebouw_archive",
        base_url="https://cg.example",
    )
    berlinphil = FakeSource(
        records=(
            perf_mention(
                "perf:10-1",
                "Paradise and the Peri",
                "Robert Schumann",
                {
                    "concert_id": "10",
                    "date": "2009-02-08",
                    "season": "2008/09",
                    "url": "https://www.digitalconcerthall.com/en/concert/10",
                    "conductors": ["Sir Simon Rattle"],  # natural order; entity is surname-first
                    "soloists": [{"name": "Sally Matthews", "discipline": "soprano"}],
                },
            ),
            person("Rattle, Sir Simon", external_id="bp:rattle"),
            person("Matthews, Sally", external_id="bp:matthews"),
        ),
        name="berlinphil",
        base_url="https://bp.example",
    )
    nyphil = FakeSource(
        records=(
            perf_mention(
                "perf:100:0:0",
                "Luisa Miller",
                "Verdi, Giuseppe",
                {
                    "programID": "100",
                    "date": "1993-06-26",
                    "season": "1992-93",
                    "eventType": "Parks",
                    "venue": "Great Lawn",
                    "location": "Manhattan, NY",
                    "conductors": ["Ghost, Unresolvable"],  # no matching person entity
                },
            ),
        ),
        name="nyphil",
        base_url="https://nyp.example",
    )
    for source in (concertgebouw, berlinphil, nyphil):
        ingest_source(session, source)


def test_derive_concerts_groups_and_resolves(session: Session) -> None:
    _seed_performances(session)
    stats = derive_concerts(session)

    concerts = session.scalars(select(Concert).order_by(Concert.date)).all()
    # cg: two dates -> two concerts; bp: one; nyphil: one
    assert len(concerts) == 4
    first = concerts[0]
    assert first.date == "1929-06-30"  # DD-MM-YYYY normalized to ISO
    assert first.venue == "Amsterdam"
    assert len(first.works) == 2  # both mentions of that evening grouped
    assert {p.name for p in first.participants} == {"Beinum, Eduard van"}

    beinum = session.scalars(select(Entity).where(Entity.label == "Eduard van Beinum")).one()
    assert first.participants[0].entity_id == beinum.id

    # natural-order conductor name resolves to the surname-first entity
    rattle_concert = next(c for c in concerts if c.url is not None)
    rattle = session.scalars(select(Entity).where(Entity.label == "Sir Simon Rattle")).one()
    by_role = {p.role: p for p in rattle_concert.participants}
    assert by_role["conductor"].entity_id == rattle.id
    assert rattle_concert.season == "2008/09"

    # soloists are participants too, with their discipline and entity link
    matthews = session.scalars(select(Entity).where(Entity.label == "Sally Matthews")).one()
    assert by_role["soloist"].name == "Sally Matthews"
    assert by_role["soloist"].discipline == "soprano"
    assert by_role["soloist"].entity_id == matthews.id

    # unresolved conductor keeps the row, without an entity link
    nyp = next(c for c in concerts if c.venue == "Great Lawn, Manhattan, NY")
    assert nyp.participants[0].name == "Ghost, Unresolvable"
    assert nyp.participants[0].entity_id is None
    assert (nyp.season, nyp.event_type) == ("1992-93", "Parks")

    assert stats.concerts == 4
    assert stats.participant_links == 4  # Beinum, Mengelberg, Rattle, Matthews
    assert stats.unresolved_participant_names == 1


def _llm_raw(title_key: str) -> dict[str, object]:
    """The normalized, source-independent payload the since-removed composer_extract wrote."""
    return {
        "_source": "llm",
        "concert_key": "https://lso.co.uk/beethoven",
        "url": "https://lso.co.uk/beethoven",
        "date": "2024-05-01",
        "venue": "Barbican",
        "conductors": ["Simon Rattle"],
        "soloists": [{"name": "Janine Jansen", "discipline": "violin"}],
        "title": title_key,
    }


def test_derive_concerts_handles_llm_source(session: Session) -> None:
    lso = FakeSource(
        records=(
            perf_mention("https://lso.co.uk/beethoven#w0", "Symphony No. 5", "Beethoven", _llm_raw("sym5")),
            perf_mention("https://lso.co.uk/beethoven#w1", "Violin Concerto", "Brahms", _llm_raw("vc")),
            person("Simon Rattle", external_id="lso:rattle"),
            person("Janine Jansen", external_id="lso:jansen"),
        ),
        name="lso",
        base_url="https://lso.co.uk",
    )
    ingest_source(session, lso)

    stats = derive_concerts(session)

    concert = session.scalars(select(Concert)).one()  # both mentions grouped by concert_key
    assert concert.external_key == "https://lso.co.uk/beethoven"
    assert (concert.date, concert.venue) == ("2024-05-01", "Barbican")
    assert len(concert.works) == 2
    by_role = {(p.role, p.name): p for p in concert.participants}
    assert ("conductor", "Simon Rattle") in by_role
    assert by_role[("soloist", "Janine Jansen")].discipline == "violin"
    assert all(p.entity_id is not None for p in concert.participants)  # verbatim names resolve
    assert (stats.concerts, stats.participant_links) == (1, 2)


def test_derive_concerts_credits_the_orchestra(session: Session) -> None:
    """Berlinphil names the orchestra per work; it becomes an ensemble
    participant resolved against the ``ensemble`` entity of the same name."""
    berlinphil = FakeSource(
        records=(
            perf_mention(
                "perf:10-1",
                "Paradise and the Peri",
                "Robert Schumann",
                {
                    "concert_id": "10",
                    "date": "2009-02-08",
                    "conductors": ["Sir Simon Rattle"],
                    "ensembles": ["Berliner Philharmoniker"],
                },
            ),
            person("Rattle, Sir Simon", external_id="bp:rattle"),
            ensemble("Berliner Philharmoniker", external_id="bp:ens"),
        ),
        name="berlinphil",
        base_url="https://bp.example",
    )
    ingest_source(session, berlinphil)

    stats = derive_concerts(session)

    orchestra = session.scalars(select(Entity).where(Entity.label == "Berliner Philharmoniker")).one()
    participant = session.scalars(
        select(ConcertParticipant).where(ConcertParticipant.role == "ensemble")
    ).one()
    assert participant.name == "Berliner Philharmoniker"
    assert participant.entity_id == orchestra.id  # the ensemble entity, not a person
    assert stats.participant_links == 2  # conductor + orchestra


def test_choir_credited_as_a_soloist_resolves_to_its_ensemble(session: Session) -> None:
    """A credit's slot says how the source filed the name, not what the name is:
    choirs turn up among the soloists. Ingest kinds those as ensembles (#174),
    so the lookup has to consult the ensemble entities for every role, not only
    for the ensemble one — otherwise the credit resolves to nothing."""
    lso = FakeSource(
        records=(
            perf_mention(
                "https://lso.co.uk/mahler#w0",
                "Symphony No. 8",
                "Mahler",
                {
                    "_source": "llm",
                    "concert_key": "https://lso.co.uk/mahler",
                    "url": "https://lso.co.uk/mahler",
                    "date": "2024-05-01",
                    "soloists": [
                        {"name": "Sally Matthews", "discipline": "soprano"},
                        {"name": "Tölzer Knabenchor", "discipline": None},
                    ],
                },
            ),
            # Both credits reach ingest as person documents — that is what the
            # extractor emits for every named participant.
            person("Sally Matthews", external_id="lso:matthews"),
            person("Tölzer Knabenchor", external_id="lso:tk"),
        ),
        name="lso",
        base_url="https://lso.co.uk",
    )
    ingest_source(session, lso)

    stats = derive_concerts(session)

    choir = session.scalars(select(Entity).where(Entity.label == "Tölzer Knabenchor")).one()
    assert choir.kind == "ensemble"
    by_name = {p.name: p for p in session.scalars(select(ConcertParticipant))}
    assert by_name["Tölzer Knabenchor"].role == "soloist"  # the credit stays verbatim
    assert by_name["Tölzer Knabenchor"].entity_id == choir.id
    assert stats.participant_links == 2


def test_a_credit_printed_with_a_respelling_resolves_to_the_cleaned_name(session: Session) -> None:
    """The person is keyed on "Watts, André"; the credit still says it twice."""
    source = FakeSource(
        records=(
            perf_mention(
                "https://lso.co.uk/watts#w0",
                "Piano Concerto No. 2",
                "Liszt",
                {
                    "_source": "llm",
                    "concert_key": "https://lso.co.uk/watts",
                    "url": "https://lso.co.uk/watts",
                    "date": "1964-05-01",
                    "soloists": [{"name": "Watts, Andre (André)", "discipline": "piano"}],
                },
            ),
            person("Watts, Andre (André)", external_id="lso:watts"),
        ),
        name="lso",
    )
    ingest_source(session, source)
    derive_concerts(session)

    credit = session.scalars(select(ConcertParticipant)).one()
    watts = session.get(Entity, credit.entity_id)
    assert watts is not None
    assert watts.label == "André Watts"
    assert credit.name == "Watts, Andre (André)"


def test_derive_concerts_handles_rco_source(session: Session) -> None:
    """RCO reports concert-level credits on every work of the concert."""
    rco = FakeSource(
        records=(
            perf_mention(
                "perf:42:0",
                "Symphony No. 5",
                "Beethoven",
                {
                    "concert_id": 42,
                    "date": "2019-11-14T20:15:00Z",
                    "venue": "Het Concertgebouw",
                    "url": "https://rco.example/concert/42",
                    "conductor": "Daniele Gatti",
                    "soloists": [{"name": "Janine Jansen", "discipline": "violin"}],
                },
            ),
            perf_mention(
                "perf:42:1",
                "Egmont Overture",
                "Beethoven",
                {
                    "concert_id": 42,
                    "date": "2019-11-14T20:15:00Z",
                    "venue": "Het Concertgebouw",
                    "url": "https://rco.example/concert/42",
                    "conductor": "Daniele Gatti",
                    "soloists": [],
                },
            ),
            person("Daniele Gatti", external_id="rco:gatti"),
            person("Janine Jansen", external_id="rco:jansen"),
        ),
        name="rco",
        base_url="https://rco.example",
    )
    ingest_source(session, rco)

    stats = derive_concerts(session)

    concert = session.scalars(select(Concert)).one()  # both works grouped by concert id
    assert concert.external_key == "42"
    assert (concert.date, concert.venue) == ("2019-11-14", "Het Concertgebouw")
    assert len(concert.works) == 2
    assert {(p.role, p.name) for p in concert.participants} == {
        ("conductor", "Daniele Gatti"),
        ("soloist", "Janine Jansen"),
    }
    assert (stats.concerts, stats.participant_links) == (1, 2)


def test_derive_concerts_handles_wienerphil_source(session: Session) -> None:
    """The Vienna Philharmonic repeats the concert on each of its works."""
    payload = {
        "concert_id": "2465",
        "date": "1842-03-28",
        "time": "12:30",
        "venue": "Hofburg Palace, Redoutensaal, Vienna, Austria",
        "location": "Hofburg Palace, Vienna, Austria",
        "title": "Philharmonic Concert",
        "url": "https://www.wienerphilharmoniker.at/en/konzerte/philharmonic-concert/2465/",
        "conductors": ["Otto Nicolai"],
        "conductor_labels": ["CONDUCTOR"],
        # the archive labels no soloist: disciplines are detail-page only
        "soloists": [{"name": "Jenny Lutzer", "discipline": None}],
        "ensembles": ["Vienna Philharmonic"],
    }
    wienerphil = FakeSource(
        records=(
            perf_mention(
                "perf:2465:0",
                "Symphony No. 7 in A Major, op. 92",
                "Beethoven",
                {**payload, "work": "Symphony No. 7 in A Major, op. 92"},
            ),
            perf_mention(
                "perf:2465:1",
                'Arie aus der Oper "Fanisca"',
                "Cherubini",
                {**payload, "work": 'Arie aus der Oper "Fanisca"'},
            ),
            person("Otto Nicolai", external_id="interpret:Otto Nicolai"),
            person("Jenny Lutzer", external_id="interpret:Jenny Lutzer"),
            ensemble("Vienna Philharmonic", external_id="interpret:Vienna Philharmonic"),
        ),
        name="wienerphil",
        base_url="https://www.wienerphilharmoniker.at",
    )
    ingest_source(session, wienerphil)

    stats = derive_concerts(session)

    concert = session.scalars(select(Concert)).one()  # both works grouped by concert id
    assert concert.external_key == "2465"
    assert concert.date == "1842-03-28"
    assert concert.venue == "Hofburg Palace, Redoutensaal, Vienna, Austria"
    assert concert.event_type == "Philharmonic Concert"
    assert concert.url == payload["url"]
    assert len(concert.works) == 2
    assert {(p.role, p.name) for p in concert.participants} == {
        ("conductor", "Otto Nicolai"),
        ("soloist", "Jenny Lutzer"),
        ("ensemble", "Vienna Philharmonic"),
    }
    assert stats.concerts == 1
    # every credit resolves: the credits and the entities are the same strings
    assert stats.unresolved_participant_names == 0


def test_derive_concerts_is_rerunnable(session: Session) -> None:
    _seed_performances(session)
    first = derive_concerts(session)
    second = derive_concerts(session)  # full rebuild: same result, no leftovers

    assert first == second
    assert session.scalar(select(func.count(Concert.id))) == 4
    assert session.scalar(select(func.count(ConcertWork.id))) == 5
    assert session.scalar(select(func.count(ConcertParticipant.id))) == 5


def test_derive_concerts_counts_each_composers_concerts(session: Session) -> None:
    _seed_performances(session)
    derive_concerts(session)
    derive_concerts(session)  # rerun replaces the counts rather than adding to them

    counts = {
        label: (row.concert_count, row.recording_count, row.programme_count)
        for label, row in session.execute(
            select(Entity.label, ComposerProgramme).join(Entity, Entity.id == ComposerProgramme.entity_id)
        )
    }
    # Beethoven: three mentions on two concerts
    assert counts == {
        "Ludwig van Beethoven": (2, 0, 2),
        "Robert Schumann": (1, 0, 1),
        "Giuseppe Verdi": (1, 0, 1),
    }


def _concert_ids(session: Session) -> dict[tuple[str, str], object]:
    return dict(
        ((source, key), concert_id)
        for concert_id, source, key in session.execute(
            select(Concert.id, Source.name, Concert.external_key).join(Source, Source.id == Concert.source_id)
        )
    )


def test_concert_ids_derive_from_source_and_key(session: Session) -> None:
    _seed_performances(session)
    derive_concerts(session)

    for (source, key), concert_id in _concert_ids(session).items():
        assert concert_id == event_uuid("concert", source, key)
    # participants and programme rows point at the same ids
    assert set(session.scalars(select(ConcertWork.concert_id))) == set(_concert_ids(session).values())


def test_concert_ids_survive_a_new_concert(session: Session) -> None:
    """A concert that sorts first must not renumber the rest — the API
    serves these ids in ``/concerts/{id}`` and links break if they move."""
    _seed_performances(session)
    derive_concerts(session)
    before = _concert_ids(session)

    ingest_source(
        session,
        FakeSource(
            records=(
                perf_mention(
                    "perf:early",
                    "Symfonie nr. 1",
                    "Brahms, Johannes",
                    {"date": "01-01-1900", "city": "Amsterdam", "conductor": "Mengelberg, Willem"},
                ),
            ),
            name="concertgebouw_archive",
            base_url="https://cg.example",
        ),
    )
    derive_concerts(session)
    after = _concert_ids(session)

    assert len(after) == len(before) + 1
    assert {key: after[key] for key in before} == before


def test_work_profile_mentions_derive_no_concert(session: Session) -> None:
    """A work page states facts about a work, not a performance. Its mention
    shares the "llm" marker with concerts and is told apart by ``_kind``, so the
    guard has to match positively or every LA Phil work page becomes a concert."""
    laphil = FakeSource(
        records=(
            perf_mention(
                "https://www.laphil.com/works/violin-concerto-beethoven#work0",
                "Violin Concerto",
                "Ludwig van Beethoven",
                {
                    "_source": "llm",
                    "_kind": "work_profile",
                    "url": "https://www.laphil.com/works/violin-concerto-beethoven",
                    "title": "Violin Concerto",
                    "composer": "Ludwig van Beethoven",
                },
            ),
        ),
        name="laphil",
        base_url="https://www.laphil.com",
    )
    ingest_source(session, laphil)

    stats = derive_concerts(session)

    assert session.scalars(select(Concert)).all() == []
    assert stats.concerts == 0


def test_a_credit_nobody_minted_resolves_to_the_ensemble_anchor(session: Session) -> None:
    """An anchor is keyed on its QID, so a credit spelling one of its names has
    no entity of the same key; the alias index is what resolves it (#350)."""
    wikidata = FakeSource(
        records=(
            ensemble(
                "Vienna Philharmonic",
                SourceClaim("also_known_as", value="Wiener Philharmoniker"),
                external_id="Q900001",
                url="https://www.wikidata.org/wiki/Q900001",
            ),
        ),
        name="wikidata_ensembles",
    )
    berlinphil = FakeSource(
        records=(
            perf_mention(
                "perf:1",
                "Symphony No. 9",
                "Beethoven, Ludwig van",
                {"concert_id": "1", "date": "2020-01-01", "ensembles": ["Wiener Philharmoniker"]},
            ),
        ),
        name="berlinphil",
    )
    ingest_source(session, wikidata)
    ingest_source(session, berlinphil)

    derive_concerts(session)

    anchor = session.scalars(select(Entity).where(Entity.dedup_key == "wikidata:Q900001")).one()
    participant = session.scalars(select(ConcertParticipant)).one()
    assert participant.entity_id == anchor.id


def test_a_new_source_in_a_known_format_needs_no_reader(session: Session) -> None:
    raw = {"concert_id": 7, "date": "2024-05-01T20:15", "venue": "Hall", "conductor": "Ann Lee"}
    ingest_source(
        session, FakeSource(records=(perf_mention("p1", "Symphony", "Brahms", raw),), name="brand_new")
    )

    assert derive_concerts(session).concerts == 1
    concert = session.scalars(select(Concert)).one()
    assert (concert.external_key, concert.date, concert.venue) == ("7", "2024-05-01", "Hall")
    assert [(p.role, p.name) for p in concert.participants] == [("conductor", "Ann Lee")]


def test_a_venue_is_tidied_and_a_blank_one_is_none() -> None:
    def venue(raw: dict[str, object]) -> str | None:
        fields = concert_fields({"date": "2024-05-01", **raw})
        assert fields is not None
        return fields.venue

    assert venue({"concert_id": 7, "venue": "Small Festival Hall,"}) == "Small Festival Hall"
    assert (
        venue({"concert_id": 7, "venue": " ", "location": "Albert\u00a0Hall  Arena"}) == "Albert Hall Arena"
    )
    assert venue({"programID": 7, "venue": "Avery Fisher Hall", "location": ""}) == "Avery Fisher Hall"
    assert venue({"_source": "llm", "concert_key": "c", "venue": ""}) is None


def test_the_title_of_a_work_is_not_the_concerts_event_type(session: Session) -> None:
    raw = {"concert_id": 7, "date": "2024-05-01", "title": "Symphony"}
    ingest_source(session, FakeSource(records=(perf_mention("p1", "Symphony", "Brahms", raw),)))

    derive_concerts(session)
    assert session.scalars(select(Concert)).one().event_type is None


def test_an_archive_loaded_under_its_old_name_too_counts_once(session: Session) -> None:
    raw = {"date": "01-05-1924", "city": "Amsterdam", "conductor": "Ann Lee", "soloists": []}
    for name in ("concertgebouw", "concertgebouw_archive"):
        ingest_source(
            session, FakeSource(records=(perf_mention("p1", "Symphony", "Brahms", raw),), name=name)
        )

    assert derive_concerts(session).concerts == 1


def test_a_dated_performance_without_a_known_concert_key_derives_none(session: Session) -> None:
    """The Royal Opera House's performances: a date and a venue, no concert."""
    raw = {"performance_id": 1, "date": "1950-05-01", "venue": "Covent Garden", "conductors": ["Ann Lee"]}
    ingest_source(session, FakeSource(records=(perf_mention("p1", "Tosca", "Puccini", raw),), name="roh"))

    assert derive_concerts(session).concerts == 0
