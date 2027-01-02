"""Property-based tests for the silver pipeline as a whole.

The unit properties (work matching, person scoring, recording clustering) each
found a place where the result depended on arrival order. These check the
promise those pieces add up to: silver is a function of the bronze documents,
not of how often or in which order they were replayed.

1. Re-ingesting the same snapshot leaves silver unchanged.
2. Replaying the same sources in any order builds the same silver.
3. Two rebuilds from the same bucket build identical silver.

Silver is compared by content (:func:`snapshot`): integer row ids and the
random work ids differ between builds by design, so every reference is
replaced by the referenced row's natural key. Entity, concert and recording
ids are deterministic (uuid5 of their natural keys) and are compared as they
are.

Each example builds its own SQLite database in a fresh temporary directory:
Hypothesis reruns the body, and function-scoped fixtures are not reset between
examples.
"""

from __future__ import annotations

import json
import tempfile
import uuid
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from composer_bronze.bucket import LocalBucket
from composer_bronze.scraper import Scraper
from composer_models import (
    Base,
    Claim,
    ComposerProgramme,
    Concert,
    ConcertParticipant,
    ConcertWork,
    Entity,
    EntityRecord,
    PersonMatch,
    RawWorkMention,
    Recording,
    RecordingParticipant,
    RecordingWork,
    RejectedClaim,
    Source,
    Work,
    WorkEntity,
    WorkIdentifier,
    WorkLink,
    WorkTitle,
)
from composer_models.db import get_engine, init_db
from composer_schema import EntityDocument, SourceClaim, WorkMentionDocument
from composer_warehouse.derived import refresh_derived
from composer_warehouse.persons import dedupe_persons
from composer_warehouse.rebuild import rebuild_silver, replayable_sources
from composer_warehouse.testing import FakeSource, ingest_source, person
from composer_warehouse.works import WorkFeatures, mention_features
from composer_warehouse.works.match import REVIEW_THRESHOLD
from hypothesis import assume, example, given, settings
from hypothesis import strategies as st
from sqlalchemy import select
from sqlalchemy.orm import Session

# --- generated sources ------------------------------------------------------

# A small vocabulary, so that records from different sources keep meeting:
# spelling variants of one composer for dedupe, title variants of one work for
# work matching, and a conductor who is also a person record.
_NAMES = (
    "Bach, Johann Sebastian",
    "Bach, J.S.",
    "Johann Sebastian Bach",
    "Mozart, Wolfgang Amadeus",
    "Mozart",
    "Beethoven, Ludwig van",
    "Beethoven",
    "Simon Rattle",
)
_BIRTHS = {"Bach": "1685", "Mozart": "1756", "Beethoven": "1770", "Simon": "1955"}
_DEATHS = {"Bach": "1750", "Mozart": "1791", "Beethoven": "1827"}
_TITLES = (
    "Symphony No. 5 in C minor, Op. 67",
    "Symphony No. 5",
    "Symphony No. 9 in D minor, Op. 125",
    "Brandenburg Concerto No. 1, BWV 1046",
    "Brandenburg Concerto No. 1",
    "Requiem in D minor, K. 626",
    "Requiem",
    "Brandenburg Concertos, BWV 1046-1051",
    "Air (from Suite No. 3, BWV 1068)",
    "Orchestral Suite No. 3, BWV 1068",
    "Songs of a Wayfarer",
    "Songs of a Traveller",
)
_COMPOSERS = (
    None,
    "Bach, Johann Sebastian",
    "Mozart, Wolfgang Amadeus",
    "Beethoven, Ludwig van",
    "Beethoven",
    "Mahler, Gustav",
)
_SOURCES = ("alpha", "beta", "gamma")
_INGESTED_AT = datetime(2024, 1, 1, tzinfo=UTC)


@st.composite
def _person(draw: st.DrawFn) -> EntityDocument:
    name = draw(st.sampled_from(_NAMES))
    key = next(k for k in _BIRTHS if k in name)
    claims: list[SourceClaim] = []
    # Dates are what corroborate a spelling variant enough to link it (see
    # test_rebuild._seed_bucket), so most persons carry them.
    if draw(st.integers(0, 3)):
        claims.append(SourceClaim("born_on", value=_BIRTHS[key]))
    if key in _DEATHS and draw(st.integers(0, 3)):
        # now and then a source swaps the years, and ingest refuses them
        died = draw(st.sampled_from([_DEATHS[key], _DEATHS[key], _DEATHS[key], str(int(_BIRTHS[key]) - 1)]))
        claims.append(SourceClaim("died_on", value=died))
    if draw(st.booleans()):
        claims.append(
            SourceClaim("has_profession", "profession", draw(st.sampled_from(["composer", "conductor"])))
        )
    if draw(st.booleans()):
        claims.append(SourceClaim("composed", "work", draw(st.sampled_from(_TITLES))))
    variant = draw(st.integers(0, 1))
    return person(name, *claims, external_id=f"p:{name}#{variant}")


def _concert_raw(key: str, title: str, conductor: str | None) -> dict[str, Any]:
    return {
        "_source": "llm",
        "concert_key": key,
        "date": "2024-05-01",
        "conductors": [conductor] if conductor else [],
        "title": title,
    }


def _recording_raw(key: str, title: str, conductor: str | None) -> dict[str, Any]:
    return {
        "_source": "llm",
        "_kind": "recording",
        "record_key": key,
        "title": f"Album {key}",
        "catalogue_number": None,
        "artists": [{"name": conductor, "role": "conductor", "discipline": None}] if conductor else [],
        "work": title,
    }


@st.composite
def _mention(draw: st.DrawFn) -> WorkMentionDocument:
    title = draw(st.sampled_from(_TITLES))
    composer = draw(st.sampled_from(_COMPOSERS))
    context = draw(st.sampled_from(["plain", "concert", "recording"]))
    key = draw(st.sampled_from(["k1", "k2"]))
    conductor = draw(st.sampled_from([None, "Simon Rattle", "Rattle, Simon"]))
    ordinal = draw(st.integers(0, 3))
    external_id = f"{context}:{key}#{ordinal}"
    if context == "concert":
        raw = _concert_raw(key, title, conductor)
    elif context == "recording":
        raw = _recording_raw(key, title, conductor)
    else:
        raw = {"title": title}
    return WorkMentionDocument(
        id=external_id,
        url=None,
        source_name="fake",
        ingested_at=_INGESTED_AT,
        title=title,
        composer=composer,
        raw=raw,
    )


# More mentions than persons: works need several mentions to meet.
_document = st.one_of(_person(), _person(), _mention(), _mention(), _mention())


Spec = tuple[str, tuple[EntityDocument | WorkMentionDocument, ...]]


@st.composite
def _specs(draw: st.DrawFn) -> list[Spec]:
    """One to three sources with distinct names, each holding a few records
    with distinct external ids (a source that repeats an id with different
    content makes the last copy win, which is an order *within* a source).

    Drawn as plain ``(name, documents)`` pairs rather than ``FakeSource``s so
    a failing example prints its documents."""
    names = draw(st.lists(st.sampled_from(_SOURCES), min_size=1, max_size=3, unique=True))
    return [
        (name, tuple(draw(st.lists(_document, min_size=1, max_size=6, unique_by=lambda d: d.id))))
        for name in names
    ]


def _fake(specs: Sequence[Spec]) -> list[FakeSource]:
    return [FakeSource(records=docs, name=name, base_url=f"https://{name}.example") for name, docs in specs]


# --- content snapshot -------------------------------------------------------

Row = tuple[Any, ...]


def _held_by(mention: RawWorkMention, arrival: bool) -> uuid.UUID | None:
    """The work a mention belongs to; with ``arrival=False`` a mention waiting
    for review counts with the work it was proposed for."""
    if arrival or mention.work_id is not None:
        return mention.work_id
    return mention.candidate_work_id if mention.match_status == "needs_review" else None


def _features(mention: RawWorkMention) -> WorkFeatures:
    return mention_features(mention.raw_title, mention.raw_composer, json.loads(mention.raw))


def _title_key(mention: RawWorkMention) -> str:
    return _features(mention).normalized_title


def _with_waiting_titles(
    titles: list[Row],
    waiting: list[RawWorkMention],
    work: dict[uuid.UUID | None, Row | None],
    source: dict[int, str],
) -> list[Row]:
    """The alias rows plus each waiting mention's title, as one of the work it
    waits on. A work holds a title once per source, however many mentions print
    it, so a waiting one counts once too."""
    held = {(work[m.candidate_work_id], _title_key(m), source[m.source_id]) for m in waiting}
    return sorted({*titles, *held}, key=repr)


def _identifiers(
    session: Session, waiting: list[RawWorkMention], source: dict[int, str]
) -> dict[tuple[uuid.UUID | None, str, str], str]:
    """(work, scheme, value) -> source, for each catalogue or opus number. A
    waiting mention's counts with the work it waits on, which holds it only when
    that mention came first and created the work."""
    identifiers: dict[tuple[uuid.UUID | None, str, str], str] = {
        (i.work_id, i.scheme, i.value): source[i.source_id] for i in session.scalars(select(WorkIdentifier))
    }
    for m in waiting:
        for scheme, value in _features(m).identifiers:
            identifiers.setdefault((m.candidate_work_id, scheme, value), source[m.source_id])
    return identifiers


def _split_by_number(session: Session) -> bool:
    """Whether a numbered title got a work of its own beside an unnumbered one
    it looks like (``match._brings_a_number``, #604): created, although its
    score is in the review band."""
    split = select(RawWorkMention.id).where(
        RawWorkMention.match_status == "created", RawWorkMention.match_score >= REVIEW_THRESHOLD
    )
    return session.scalars(split.limit(1)).first() is not None


def snapshot(session: Session, *, arrival: bool = True) -> dict[str, list[Row]]:
    """Every silver table as a sorted list of rows, keyed by content.

    Timestamps and run ids are provenance, not content, and are left out.
    Integer ids are replaced by the natural key of the row they point at:
    ``(source, external_id)`` for records and mentions. A work, whose id is
    random, is known by the mentions it holds.

    ``arrival=False`` also leaves out what records the order documents
    arrived in rather than what they say (see
    :func:`test_source_order_does_not_matter`): entity labels, a work's
    canonical title and the features read from it, and how each mention was
    resolved when it arrived (so a mention waiting for review counts, with its
    title, as part of the work it was proposed for).
    """
    source = {s.id: s.name for s in session.scalars(select(Source))}
    mention = {m.id: (source[m.source_id], m.external_id) for m in session.scalars(select(RawWorkMention))}
    held: dict[uuid.UUID, list[Row]] = {}
    for m in session.scalars(select(RawWorkMention)):
        if (held_by := _held_by(m, arrival)) is not None:
            held.setdefault(held_by, []).append(mention[m.id])
    work: dict[uuid.UUID | None, Row | None] = {None: None}
    for w in session.scalars(select(Work)):
        work[w.id] = tuple(sorted(held.get(w.id, [])))
    record: dict[int | None, Row | None] = {None: None}
    for r in session.scalars(select(EntityRecord)):
        record[r.id] = (source[r.source_id], r.external_id)

    def rows(model: type[Any], dump: Callable[[Any], Row]) -> list[Row]:
        return sorted((dump(row) for row in session.scalars(select(model))), key=repr)

    def named(*values: Any) -> Row:
        return values if arrival else ()

    # A title waiting for review is no alias yet; without arrival it counts as
    # one of the work it waits on (see test_source_order_does_not_matter).
    titles = rows(WorkTitle, lambda t: (work[t.work_id], t.title_key, source[t.source_id], *named(t.title)))
    waiting = list(
        session.scalars(select(RawWorkMention).where(RawWorkMention.match_status == "needs_review"))
    )
    if not arrival:
        titles = _with_waiting_titles(titles, waiting, work, source)
    identifiers = _identifiers(session, [] if arrival else waiting, source)

    return {
        "sources": rows(Source, lambda s: (s.name, s.base_url)),
        "entities": rows(
            Entity, lambda e: (e.id, e.kind, e.dedup_key, e.canonical_entity_id, *named(e.label))
        ),
        "entity_records": rows(
            EntityRecord, lambda r: (record[r.id], r.entity_id, r.name, r.language, r.url, r.raw)
        ),
        "claims": rows(
            Claim,
            lambda c: (
                c.subject_id,
                c.predicate,
                c.object_id,
                c.value,
                c.qualifiers,
                source[c.source_id],
                record[c.record_id],
            ),
        ),
        "rejected_claims": rows(
            RejectedClaim,
            lambda c: (
                c.subject_id,
                c.predicate,
                c.object_id,
                c.value,
                c.qualifiers,
                c.reason,
                source[c.source_id],
                record[c.record_id],
            ),
        ),
        "works": rows(
            Work,
            lambda w: (
                work[w.id],
                w.composer_entity_id,
                w.premiere_date,
                w.premiere_place,
                source.get(w.premiere_source_id) if w.premiere_source_id is not None else None,
                *named(
                    w.canonical_title,
                    w.title_key,
                    w.work_type,
                    w.opus_number,
                    w.catalogue_prefix,
                    w.catalogue_number,
                    w.musical_key,
                    w.number,
                ),
            ),
        ),
        "work_titles": titles,
        "raw_work_mentions": rows(
            RawWorkMention,
            lambda m: (
                mention[m.id],
                m.raw_composer,
                m.raw_title,
                m.language,
                m.raw,
                m.composer_entity_id,
                work[_held_by(m, arrival)],
                *named(m.match_status, m.match_score, m.match_method, work[m.candidate_work_id]),
            ),
        ),
        "work_identifiers": sorted(
            ((work[w], scheme, value, *named(by)) for (w, scheme, value), by in identifiers.items()), key=repr
        ),
        "work_links": rows(
            WorkLink, lambda link: (work[link.work_id], link.relation, work[link.target_work_id], link.method)
        ),
        "work_entities": rows(WorkEntity, lambda we: (work[we.work_id], we.entity_id, source[we.source_id])),
        "person_matches": rows(
            PersonMatch, lambda pm: (pm.entity_id, pm.canonical_entity_id, pm.score, pm.method, pm.status)
        ),
        "concerts": rows(
            Concert,
            lambda c: (
                c.id,
                source[c.source_id],
                c.external_key,
                c.date,
                c.venue,
                c.season,
                c.event_type,
                c.url,
            ),
        ),
        "concert_participants": rows(
            ConcertParticipant, lambda p: (p.concert_id, p.role, p.name, p.discipline, p.entity_id)
        ),
        "concert_works": rows(ConcertWork, lambda cw: (cw.concert_id, mention[cw.mention_id])),
        "recordings": rows(
            Recording,
            lambda r: (
                r.id,
                source[r.source_id],
                r.external_key,
                r.title,
                r.release_date,
                r.label,
                r.catalogue_number,
                r.format,
                r.url,
            ),
        ),
        "recording_participants": rows(
            RecordingParticipant, lambda p: (p.recording_id, p.role, p.name, p.discipline, p.entity_id)
        ),
        "recording_works": rows(RecordingWork, lambda rw: (rw.recording_id, mention[rw.mention_id])),
        "composer_programmes": rows(
            ComposerProgramme,
            lambda cp: (cp.entity_id, cp.concert_count, cp.recording_count, cp.programme_count),
        ),
    }


# ingest_runs is provenance; entity_connections is the graph snapshot that
# export-neo4j writes, never part of a silver build; derived_state fingerprints a
# build by its run times.
_NOT_CONTENT = {"ingest_runs", "entity_connections", "derived_state"}


def test_snapshot_covers_every_silver_table() -> None:
    """A table added to the models must be added to :func:`snapshot` (or to
    ``_NOT_CONTENT``), or these properties would silently stop checking it."""
    factory = init_db(get_engine("sqlite://"))
    with factory() as session:
        assert set(snapshot(session)) == set(Base.metadata.tables) - _NOT_CONTENT


# --- properties -------------------------------------------------------------


def _mention_doc(title: str, external_id: str = "plain:k1#0") -> WorkMentionDocument:
    return WorkMentionDocument(
        id=external_id,
        url=None,
        source_name="fake",
        ingested_at=_INGESTED_AT,
        title=title,
        composer=None,
        raw={"title": title},
    )


_OPUS_67 = _mention_doc("Symphony No. 5 in C minor, Op. 67")
_BACH = person("Bach, Johann Sebastian", external_id="p:Bach, Johann Sebastian#0")

# Generated persons seldom link (a spelling variant needs dates backed by two
# sources), so each property also runs on one that does: "Bach, J.S." folds
# into "Bach, Johann Sebastian", and the BWV 1046 work points at its set.
_LIFETIME = (SourceClaim("born_on", value="1685"), SourceClaim("died_on", value="1750"))
_JS = person("Bach, J.S.", *_LIFETIME, external_id="p:Bach, J.S.#0")
_LINKED: list[Spec] = [
    (
        "alpha",
        (
            person("Bach, Johann Sebastian", *_LIFETIME, external_id="p:Bach, Johann Sebastian#0"),
            _JS,
            _mention_doc("Brandenburg Concerto No. 1, BWV 1046"),
        ),
    ),
    ("beta", (_JS, _mention_doc("Brandenburg Concertos, BWV 1046-1051"))),
]


_SETTINGS = settings(max_examples=20, deadline=None)


def _derive(session: Session) -> None:
    """The passes a rebuild runs after the replay (see ``rebuild._replay``)."""
    dedupe_persons(session)
    refresh_derived(session)


@contextmanager
def _silver(db: Path) -> Generator[Session]:
    """A session on a fresh SQLite silver database at ``db``."""
    engine = get_engine(f"sqlite:///{db}")
    try:
        with init_db(engine)() as session:
            yield session
    finally:
        engine.dispose()


def _build(sources: Sequence[FakeSource], db: Path, *, arrival: bool = True) -> dict[str, list[Row]]:
    with _silver(db) as session:
        for source in sources:
            ingest_source(session, source)
        if not arrival:
            assume(not _split_by_number(session))
        _derive(session)
        return snapshot(session, arrival=arrival)


@_SETTINGS
@given(_specs())
@example(_LINKED)
def test_reingest_is_a_no_op(specs: list[Spec]) -> None:
    """Ingesting the same documents again changes nothing, neither the
    ingested rows nor what the derivation passes make of them."""
    sources = _fake(specs)
    with tempfile.TemporaryDirectory() as tmp:
        with _silver(Path(tmp) / "silver.db") as session:
            for source in sources:
                ingest_source(session, source)
            ingested = snapshot(session)
            for source in sources:
                ingest_source(session, source)
            assert snapshot(session) == ingested

            _derive(session)
            derived = snapshot(session)
            for source in sources:
                ingest_source(session, source)
            _derive(session)
            assert snapshot(session) == derived


@_SETTINGS
@given(_specs(), st.permutations(range(3)))
@example(_LINKED, (1, 0, 2))
# The shrunk inputs of the arrival effects the docstring names, which
# compare equal once those are left out:
# - the first copy of a mention is "created", the second "auto_matched";
@example([("alpha", (_OPUS_67,)), ("beta", (_OPUS_67,))], (1, 0, 2))
# - two spellings of one dedup key: the entity is labelled by the first;
@example(
    [
        ("alpha", (_BACH,)),
        ("beta", (person("Johann Sebastian Bach", external_id="p:Johann Sebastian Bach#0"),)),
        ("gamma", (_BACH,)),
    ],
    (1, 0, 2),
)
# - two titles of one work: the work is titled by the first;
@example([("alpha", (_mention_doc("Symphony No. 5"),)), ("beta", (_OPUS_67,))], (1, 0, 2))
# - two titles in the review band: the first is the work, the second waits.
@example(
    [("beta", (_mention_doc("Songs of a Wayfarer"),)), ("gamma", (_mention_doc("Songs of a Traveller"),))],
    (1, 0, 2),
)
# - a waiting title's catalogue number counts with the work it waits on;
@example(
    [
        ("alpha", (_mention_doc("Brandenburg Concerto No. 1"),)),
        ("beta", (_mention_doc("Brandenburg Concertos, BWV 1046-1051"),)),
    ],
    (1, 0, 2),
)
# - one title waiting twice in a source is one alias of the work it waits on (#567);
@example(
    [
        ("beta", (_mention_doc("Requiem"),)),
        (
            "gamma",
            (
                _mention_doc("Requiem in D minor, K. 626"),
                _mention_doc("Requiem", external_id="plain:k1#1"),
                _mention_doc("REQUIEM", external_id="plain:k1#2"),
            ),
        ),
    ],
    (1, 0, 2),
)
# - (no arrival effect: a set and one piece of it never wait on each other)
@example(
    [
        ("beta", (_mention_doc("Brandenburg Concerto No. 1, BWV 1046"),)),
        (
            "gamma",
            (
                _mention_doc("Brandenburg Concerto No. 1", external_id="plain:k1#1"),
                _mention_doc("Brandenburg Concertos, BWV 1046-1051"),
            ),
        ),
    ],
    (0, 2, 1),
)
def test_source_order_does_not_matter(specs: list[Spec], order: tuple[int, ...]) -> None:
    """Replaying the same sources in another order builds the same silver,
    apart from what records the arrival order itself (``arrival=False``).

    That part is first-come by design, not by accident of the matcher:

    - an entity is labelled by the first record (or claim, or mention
      composer) that names it. Its id and dedup key don't depend on the
      spelling, so "Bach, Johann Sebastian" and "Johann Sebastian Bach" are one
      entity whichever comes first, but only one spelling can be its label;
    - a work is created from the first mention that resolves to nothing, and
      takes its title and the features read from it. Later mentions match it
      and become aliases (``work_titles``, compared here by their key, since a
      source's first spelling is the one kept);
    - a mention's ``match_status``, score, method and review candidate say how
      it was resolved when it arrived: the first copy of a work is "created",
      the next "auto_matched". Of two titles in the review band, the first
      creates the work and the second waits for review against it (its title
      no alias yet), so here a waiting mention, its title and its catalogue
      or opus number count with the work it waits on;
    - a numbered title that only looks like an unnumbered work gets a work of
      its own, but the unnumbered one waits for review when it comes second
      (#604): two works or one, by order. Nothing here can tell which, so
      those inputs are left out (``_split_by_number``).

    What the order must not change, and this checks, is the substance: which
    entities there are and how they are linked, which mentions share a work,
    the claims, aliases, identifiers, links, concerts and recordings.
    """
    shuffled = [specs[i] for i in order if i < len(specs)]
    with tempfile.TemporaryDirectory() as tmp:
        given_order = _build(_fake(specs), Path(tmp) / "given.db", arrival=False)
        assert _build(_fake(shuffled), Path(tmp) / "shuffled.db", arrival=False) == given_order


@_SETTINGS
@given(_specs())
@example(_LINKED)
def test_rebuild_is_deterministic(specs: list[Spec]) -> None:
    """Two ``rebuild_silver`` runs from one bucket build the same silver. The
    second rebuild replaces the first, so it also carries over whatever review
    decisions the first left behind (none here: nothing is reviewed)."""
    with tempfile.TemporaryDirectory() as tmp:
        bucket = LocalBucket(Path(tmp) / "bucket")
        for source in _fake(specs):
            Scraper(source).fetch_to_bucket(bucket)
        replay = replayable_sources(bucket)

        url = f"sqlite:///{Path(tmp) / 'silver.db'}"
        built: list[dict[str, list[Row]]] = []
        for _ in range(2):
            rebuild_silver(bucket, url, "silver", sources=replay)
            engine = get_engine(url)
            with Session(engine) as session:
                built.append(snapshot(session))
            engine.dispose()
        assert built[0] == built[1]
