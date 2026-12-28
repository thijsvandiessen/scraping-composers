"""Property-based tests for promote: invariants that must hold for any silver,
not only the hand-built ones ``test_promote.py`` spells out.

``promote`` rebuilds gold from silver on every run, so it must be idempotent,
may only ever copy what silver holds, and must keep the concert and recording
ids that ``/v1/concerts/{id}`` links rely on.

Each example ingests a small generated silver: a few sources whose records are
drawn from a fixed vocabulary of composers, titles, performers and places, so
dedupe, work matching and the concert and recording derivations actually meet.
Silver and gold are fresh SQLite files under a temp dir per example, since
Hypothesis reruns the body without resetting function-scoped fixtures.
"""

from __future__ import annotations

import tempfile
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from composer_build import build_target
from composer_gold import promote
from composer_models import (
    Claim,
    Concert,
    ConcertParticipant,
    ConcertWork,
    Entity,
    EntityConnections,
    EntityRecord,
    RawWorkMention,
    Recording,
    RecordingParticipant,
    RecordingWork,
    Source,
    Work,
    WorkEntity,
    WorkTitle,
)
from composer_models.db import get_engine, init_db
from composer_schema import EntityDocument, SourceClaim, WorkMentionDocument
from composer_warehouse.derived import refresh_derived
from composer_warehouse.persons import dedupe_persons
from composer_warehouse.testing import FakeSource, ensemble, ingest_source, perf_mention, person
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import select
from sqlalchemy.orm import Session

# --- the generator --------------------------------------------------------

# Spellings that dedupe and work matching should bring together, and some that
# they shouldn't.
_COMPOSERS = ("Beethoven, Ludwig van", "Ludwig van Beethoven", "Mahler, Gustav", "Brahms, Johannes")
_TITLES = ("Symphony No. 5, Op. 67", "Sinfonie Nr. 5, op. 67", "Symphony No. 9", "Egmont Overture")
_PERFORMERS = ("Rattle, Simon", "Simon Rattle", "Jansen, Janine", "Ghost, Unlisted")
_ENSEMBLES = ("Berliner Philharmoniker", "Berlin Philharmonic")
_PLACES = ("Vienna", "Bonn", "Atlantis")
_SOURCES = ("archive", "label", "encyclopedia")

# A QID on some records is what lets dedupe's anchor pass and
# ``anchor_ensembles`` link the spellings without one, so silver has duplicates.
_QIDS = {
    "Beethoven, Ludwig van": "Q255",
    "Mahler, Gustav": "Q7304",
    "Rattle, Simon": "Q296792",
    "Berliner Philharmoniker": "Q154685",
}


def _qid_url(name: str, anchored: bool) -> str | None:
    qid = _QIDS.get(name) if anchored else None
    return f"https://www.wikidata.org/wiki/{qid}" if qid else None


_person_docs = st.builds(
    lambda name, place, profession, anchored: person(
        name,
        *([SourceClaim("born_in", "place", place)] if place else []),
        *([SourceClaim("has_profession", "profession", "composer")] if profession else []),
        external_id=f"{name}{'#q' if anchored else ''}",
        url=_qid_url(name, anchored),
    ),
    st.sampled_from(_COMPOSERS + _PERFORMERS),
    st.sampled_from((None, *_PLACES)),
    st.booleans(),
    st.booleans(),
)
_ensemble_docs = st.builds(
    lambda name, anchored: ensemble(
        name, external_id=f"{name}{'#q' if anchored else ''}", url=_qid_url(name, anchored)
    ),
    st.sampled_from(_ENSEMBLES),
    st.booleans(),
)


@st.composite
def _concert(draw: st.DrawFn) -> dict[str, Any]:
    return {
        "_source": "llm",
        "concert_key": f"https://archive.example/concert/{draw(st.integers(1, 3))}",
        "date": draw(st.sampled_from(("1910-01-02", "1929-06-30", None))),
        "venue": draw(st.sampled_from(("Musikverein", None))),
        "conductors": draw(st.lists(st.sampled_from(_PERFORMERS), max_size=2, unique=True)),
        "ensembles": draw(st.lists(st.sampled_from(_ENSEMBLES), max_size=1)),
    }


@st.composite
def _recording(draw: st.DrawFn) -> dict[str, Any]:
    catalogue = draw(st.sampled_from(("486 1234", "BIS-2476", None)))
    page = f"https://label.example/album/{draw(st.integers(1, 2))}"
    return {
        "_source": "llm",
        "_kind": "recording",
        "record_key": f"{page}#{catalogue}",
        "url": page,
        "title": draw(st.sampled_from(("Beethoven: Symphonies", "Mahler 9"))),
        "catalogue_number": catalogue,
        "artists": [
            {"name": name, "role": role, "discipline": None}
            for name, role in draw(
                st.lists(
                    st.tuples(
                        st.sampled_from(_PERFORMERS + _ENSEMBLES), st.sampled_from(("conductor", "soloist"))
                    ),
                    max_size=2,
                    unique_by=lambda artist: artist[0],
                )
            )
        ],
    }


_mention_docs = st.tuples(
    st.sampled_from(_TITLES),
    st.sampled_from(_COMPOSERS),
    st.one_of(st.just({"_source": "llm"}), _concert(), _concert(), _recording(), _recording()),
)

_records = st.lists(
    st.one_of(_person_docs, _ensemble_docs, _mention_docs, _mention_docs), min_size=2, max_size=12
)
_silver = st.dictionaries(st.sampled_from(_SOURCES), _records, min_size=1, max_size=3)

Spec = dict[str, list[EntityDocument | tuple[str, str, dict[str, Any]]]]


def _source(name: str, records: list[EntityDocument | tuple[str, str, dict[str, Any]]]) -> FakeSource:
    docs: list[EntityDocument | WorkMentionDocument] = []
    for i, record in enumerate(records):
        if isinstance(record, EntityDocument):
            docs.append(record)
        else:
            title, composer, raw = record
            key = raw.get("record_key") or raw.get("concert_key") or name
            docs.append(perf_mention(f"{key}#{i}", title, composer, raw))
    return FakeSource(records=tuple(docs), name=name, base_url=f"https://{name}.example")


@contextmanager
def _silver_session(spec: Spec, root: Path) -> Generator[Session]:
    """A silver built the way ``rebuild-silver`` builds it: ingest every
    source, dedupe persons, then refresh the derived tables."""
    factory = init_db(get_engine(f"sqlite:///{root / 'silver.db'}"))
    with factory() as session:
        for name, records in spec.items():
            ingest_source(session, _source(name, records))
        dedupe_persons(session)
        refresh_derived(session)
        yield session


def _gold(path: Path) -> Session:
    return init_db(get_engine(f"sqlite:///{path}"))()


# --- content snapshots ----------------------------------------------------

EntityKey = tuple[str, str]  # (kind, dedup_key): an entity's natural key


def _entity_keys(session: Session) -> dict[uuid.UUID, EntityKey]:
    return {e.id: (e.kind, e.dedup_key) for e in session.scalars(select(Entity))}


def _sources(session: Session) -> dict[int, str]:
    return {s.id: s.name for s in session.scalars(select(Source))}


def _snapshot(session: Session) -> dict[str, frozenset[Any]]:
    """Gold by content: every row keyed on natural keys, not generated ids
    (the concert and recording ids are natural keys too: see property 3)."""
    ents = _entity_keys(session)
    srcs = _sources(session)

    def ent(entity_id: uuid.UUID | None) -> EntityKey | None:
        return ents[entity_id] if entity_id is not None else None

    works = {
        w.id: (ent(w.composer_entity_id), w.title_key, w.canonical_title)
        for w in session.scalars(select(Work))
    }
    mentions = {m.id: (srcs[m.source_id], m.external_id) for m in session.scalars(select(RawWorkMention))}
    return {
        "entities": frozenset((e.kind, e.dedup_key, e.label) for e in session.scalars(select(Entity))),
        "records": frozenset(
            (srcs[r.source_id], r.external_id, ent(r.entity_id), r.name)
            for r in session.scalars(select(EntityRecord))
        ),
        "claims": frozenset(
            (ent(c.subject_id), c.predicate, ent(c.object_id), c.value, c.qualifiers, srcs[c.source_id])
            for c in session.scalars(select(Claim))
        ),
        "works": frozenset(works.values()),
        "titles": frozenset((works[t.work_id], t.title_key) for t in session.scalars(select(WorkTitle))),
        "mentions": frozenset(
            (
                mentions[m.id],
                ent(m.composer_entity_id),
                works.get(m.work_id) if m.work_id else None,
                m.match_status,
            )
            for m in session.scalars(select(RawWorkMention))
        ),
        "work_entities": frozenset(
            (works[w.work_id], ent(w.entity_id), srcs[w.source_id])
            for w in session.scalars(select(WorkEntity))
        ),
        "concerts": frozenset(
            (c.id, srcs[c.source_id], c.external_key, c.date, c.venue)
            for c in session.scalars(select(Concert))
        ),
        "concert_participants": frozenset(
            (p.concert_id, p.role, p.name, ent(p.entity_id))
            for p in session.scalars(select(ConcertParticipant))
        ),
        "concert_works": frozenset(
            (w.concert_id, mentions[w.mention_id]) for w in session.scalars(select(ConcertWork))
        ),
        "recordings": frozenset(
            (r.id, srcs[r.source_id], r.external_key, r.title, r.catalogue_number)
            for r in session.scalars(select(Recording))
        ),
        "recording_participants": frozenset(
            (p.recording_id, p.role, p.name, ent(p.entity_id))
            for p in session.scalars(select(RecordingParticipant))
        ),
        "recording_works": frozenset(
            (w.recording_id, mentions[w.mention_id]) for w in session.scalars(select(RecordingWork))
        ),
    }


def _event_ids(session: Session) -> dict[str, set[tuple[uuid.UUID, str, str]]]:
    srcs = _sources(session)
    return {
        "concerts": {(c.id, srcs[c.source_id], c.external_key) for c in session.scalars(select(Concert))},
        "recordings": {(r.id, srcs[r.source_id], r.external_key) for r in session.scalars(select(Recording))},
    }


# --- the properties -------------------------------------------------------

_settings = settings(max_examples=15, deadline=None, suppress_health_check=[HealthCheck.too_slow])


@_settings
@given(_silver)
def test_promoting_twice_gives_the_same_gold(spec: Spec) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _silver_session(spec, root) as silver:
            promote(silver, build_target(f"sqlite:///{root / 'once.db'}", "gold"))
            promote(silver, build_target(f"sqlite:///{root / 'twice.db'}", "gold"))
            promote(silver, build_target(f"sqlite:///{root / 'twice.db'}", "gold"))  # over an existing gold
        with _gold(root / "once.db") as once, _gold(root / "twice.db") as twice:
            assert _snapshot(twice) == _snapshot(once)
            assert once.scalar(select(EntityConnections.entity_id)) is None  # promote empties the snapshot


@_settings
@given(_silver)
def test_gold_holds_only_what_silver_holds(spec: Spec) -> None:
    """Every gold row traces back to a silver one, re-pointed at its canonical,
    and nothing silver merged away appears as a row of its own."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _silver_session(spec, root) as silver, _gold(root / "gold.db") as gold:
            promote(silver, build_target(f"sqlite:///{root / 'gold.db'}", "gold"))
            silver_entities = {e.id: e for e in silver.scalars(select(Entity))}
            canonical = {i: e.canonical_entity_id or i for i, e in silver_entities.items()}

            for e in gold.scalars(select(Entity)):
                original = silver_entities[e.id]
                assert (e.kind, e.dedup_key, e.label) == (original.kind, original.dedup_key, original.label)
                assert original.canonical_entity_id is None  # no duplicate survives as its own row

            silver_claims = {
                (
                    canonical[c.subject_id],
                    c.predicate,
                    c.object_id and canonical[c.object_id],
                    c.value,
                    c.source_id,
                )
                for c in silver.scalars(select(Claim))
            }
            for c in gold.scalars(select(Claim)):
                assert (c.subject_id, c.predicate, c.object_id, c.value, c.source_id) in silver_claims

            # folded works are deleted from silver, so a gold work must still be there
            silver_works = {w.id: (w.composer_entity_id, w.title_key) for w in silver.scalars(select(Work))}
            programmed: set[uuid.UUID] = set()  # works gold added for titles silver has in review
            for w in gold.scalars(select(Work)):
                if w.id not in silver_works:
                    programmed.add(w.id)
                    continue
                composer, title_key = silver_works[w.id]
                assert w.title_key == title_key
                assert w.composer_entity_id in (None, composer and canonical[composer])

            silver_concerts = {(c.id, c.source_id, c.external_key) for c in silver.scalars(select(Concert))}
            assert {
                (c.id, c.source_id, c.external_key) for c in gold.scalars(select(Concert))
            } <= silver_concerts
            silver_recordings = {
                (r.id, r.source_id, r.external_key) for r in silver.scalars(select(Recording))
            }
            assert {
                (r.id, r.source_id, r.external_key) for r in gold.scalars(select(Recording))
            } <= silver_recordings

            silver_mentions = {m.id: m.work_id for m in silver.scalars(select(RawWorkMention))}
            for m in gold.scalars(select(RawWorkMention)):
                if m.work_id in programmed:
                    assert silver_mentions[m.id] is None
                    assert m.match_status == "needs_review"
                else:
                    assert silver_mentions[m.id] == m.work_id


@_settings
@given(_silver)
def test_concert_and_recording_ids_survive_derive_and_promote(spec: Spec) -> None:
    """The ids are ``event_uuid``s of the source and its own key, so gold
    serves silver's ids, and a re-derive followed by another promote serves
    the same ones again."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _silver_session(spec, root) as silver:
            derived = _event_ids(silver)
            promote(silver, build_target(f"sqlite:///{root / 'first.db'}", "gold"))
            refresh_derived(silver)
            assert _event_ids(silver) == derived
            promote(silver, build_target(f"sqlite:///{root / 'second.db'}", "gold"))
        with _gold(root / "first.db") as first, _gold(root / "second.db") as second:
            assert _event_ids(first) == derived
            assert _event_ids(second) == derived
