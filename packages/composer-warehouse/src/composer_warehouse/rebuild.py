"""Rebuild the silver database from the bucket with the current heuristics.

The silver database mixes verbatim records with interpretation (entity
resolution, claims, work matching) that is baked in at first ingest — a new
record benefits from improved normalization or matching, an old one never
does. ``rebuild_silver`` closes that gap: it replays every document snapshot
of every source in the bucket (the bronze tier — the only place the full
documents, claims included, live) into a fresh database, re-runs the
derivation passes (work links, concerts, recordings), and atomically swaps the
result in. Persons are deduped before those passes run, so the works a
composer's duplicate entities split apart during the replay are folded
together against the canonical composer (#362).

What gets replayed comes from the bucket itself, not from
``composer_scrapers.REGISTRY``: a crawl-config source has no adapter, but the
``extract`` step writes its LLM-derived documents into the bucket in exactly
the format a scraper writes, and those documents are the only source of
recordings. Driving the replay off the registry silently dropped every one of
them (#182).

Human review decisions survive the rebuild. They are collected from the old
database first and re-applied after the replay:

- person matches (``person-review --accept/--reject``) carry over directly —
  entity ids are deterministic (uuid5 of kind + dedup key), so the same
  person gets the same id in the new database;
- manual work matches (``review --accept/--new``) are re-resolved by the
  work's ``(composer, title key)`` because work ids are random and change
  across rebuilds; the target work is created if matching no longer produces
  it.

The swap is atomic on both backends: a file replace on SQLite, a schema
rename on Postgres (see :mod:`composer_build.postgres`).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from composer_bronze.bucket import Bucket, all_document_run_ids
from composer_bronze.scraper import iter_all_from_bucket
from composer_build import Phases, build_target, run_build
from composer_models import Base, Entity, PersonMatch, RawWorkMention, Source, Work
from composer_models.alembic_support import stamp_head
from composer_models.db import get_engine, init_db
from sqlalchemy import Engine, inspect, select
from sqlalchemy.orm import Session

from .credits import derive_credits
from .derived import refresh_derived
from .ingestion import ingest_documents, load_caches, new_work
from .persons import dedupe_persons
from .renamed import RENAMED_SOURCES
from .works import add_alias, extract_features

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class RebuildStats:
    sources_replayed: int = 0
    records_seen: int = 0
    records_new: int = 0
    persons_auto_linked: int = 0
    person_merges_refused: int = 0
    person_decisions_applied: int = 0
    person_decisions_dropped: int = 0
    work_decisions_applied: int = 0
    work_decisions_dropped: int = 0
    places_linked: int = 0
    genres_linked: int = 0
    ensembles_anchored: int = 0
    works_merged: int = 0
    work_links: int = 0
    work_entities_linked: int = 0
    concerts: int = 0
    recordings: int = 0


@dataclass(frozen=True)
class PersonDecision:
    """A reviewed person-duplicate pair, portable across rebuilds by its
    deterministic entity ids."""

    entity_id: uuid.UUID
    canonical_entity_id: uuid.UUID
    status: str  # accepted | rejected
    score: float
    method: str | None


@dataclass(frozen=True)
class WorkDecision:
    """A manual work match, keyed by the mention's identity and the work's
    ``(composer, title key)`` — work ids don't survive a rebuild."""

    source_name: str
    external_id: str
    composer_entity_id: uuid.UUID | None
    canonical_title: str
    title_key: str


def collect_decisions(session: Session) -> tuple[list[PersonDecision], list[WorkDecision]]:
    """Snapshot the human review decisions to re-apply after a rebuild."""
    person_decisions = [
        PersonDecision(
            entity_id=m.entity_id,
            canonical_entity_id=m.canonical_entity_id,
            status=m.status,
            score=m.score,
            method=m.method,
        )
        for m in session.scalars(select(PersonMatch).where(PersonMatch.status.in_(["accepted", "rejected"])))
    ]
    work_decisions = [
        WorkDecision(
            source_name=source_name,
            external_id=external_id,
            composer_entity_id=work.composer_entity_id,
            canonical_title=work.canonical_title,
            title_key=work.title_key,
        )
        for source_name, external_id, work in session.execute(
            select(Source.name, RawWorkMention.external_id, Work)
            .join(RawWorkMention, RawWorkMention.source_id == Source.id)
            .join(Work, Work.id == RawWorkMention.work_id)
            .where(RawWorkMention.match_status == "manual_matched")
        )
    ]
    return person_decisions, work_decisions


def _apply_person_decisions(session: Session, decisions: Sequence[PersonDecision]) -> tuple[int, int]:
    """Re-insert reviewed person pairs; accepted ones re-link the duplicate.

    Runs before ``dedupe_persons`` so the carried rows land in its decided set:
    accepted pairs stay linked, rejected pairs are not re-proposed. Decisions
    whose entities no longer exist (the source stopped reporting them) drop.

    The link written here is provisional — ``dedupe_persons`` rebuilds every
    person link from the clusters these rows imply, so an accepted pair ends up
    pointing at its cluster's canonical rather than at the entity the reviewer
    happened to see. It is written anyway so the carry-over stands on its own
    when the dedupe pass is skipped.
    """
    applied = dropped = 0
    for decision in decisions:
        duplicate = session.get(Entity, decision.entity_id)
        canonical = session.get(Entity, decision.canonical_entity_id)
        if duplicate is None or canonical is None:
            dropped += 1
            continue
        session.add(
            PersonMatch(
                entity_id=decision.entity_id,
                canonical_entity_id=decision.canonical_entity_id,
                score=decision.score,
                method=decision.method,
                status=decision.status,
            )
        )
        if decision.status == "accepted":
            duplicate.canonical_entity_id = decision.canonical_entity_id
        applied += 1
    session.flush()
    return applied, dropped


def _apply_work_decisions(session: Session, decisions: Sequence[WorkDecision]) -> tuple[int, int]:
    """Re-apply manual work matches, re-resolving (or re-creating) the work."""
    applied = dropped = 0
    for decision in decisions:
        mention = session.scalar(
            select(RawWorkMention)
            .join(Source, Source.id == RawWorkMention.source_id)
            .where(Source.name == decision.source_name, RawWorkMention.external_id == decision.external_id)
        )
        composer_exists = decision.composer_entity_id is None or (
            session.get(Entity, decision.composer_entity_id) is not None
        )
        if mention is None or not composer_exists:
            dropped += 1
            continue
        work = session.scalar(
            select(Work).where(
                Work.composer_entity_id == decision.composer_entity_id,
                Work.title_key == decision.title_key,
            )
        )
        if work is None:
            composer_id = decision.composer_entity_id
            composer = session.get(Entity, composer_id) if composer_id is not None else None
            work = new_work(
                composer_id,
                decision.canonical_title,
                extract_features(decision.canonical_title, composer=composer.label if composer else None),
            )
            session.add(work)
            session.flush()
        mention.work_id = work.id
        mention.match_status = "manual_matched"
        mention.match_method = "manual"
        add_alias(session, work.id, mention.raw_title, mention.source_id)
        applied += 1
    session.flush()
    return applied, dropped


def replayable_sources(bucket: Bucket) -> list[tuple[str, list[str]]]:
    """Every bucket source worth replaying, with the run ids to replay for it.

    The source list is the bucket's own (``list_sources``), so crawl-config
    sources — which have no adapter to look up — are replayed like any other.
    Each gets *all* of its loadable ``documents`` runs rather than the latest
    one, matching what ``load`` and the admin API already do: ingestion is
    idempotent per external_id, so the union is every unique record ever seen.
    The ``kind`` filter is what makes that safe — a crawl source's newest
    snapshot is often raw ``pages``, which ``deserialize_document`` refuses.

    Sources whose only snapshots are raw pages (crawled but not yet extracted)
    have nothing loadable and are left out. So is the copy a renamed source left
    under its old name (:data:`~.renamed.RENAMED_SOURCES`), once the new name
    has something to replay.
    """
    with_runs = ((name, all_document_run_ids(bucket, name)) for name in bucket.list_sources())
    replayable = {name: run_ids for name, run_ids in with_runs if run_ids}
    for old, new in RENAMED_SOURCES.items():
        if new in replayable and replayable.pop(old, None):
            log.info("not replaying %s: the source is now %s, which the bucket has too", old, new)
    return list(replayable.items())


class NothingToReplayError(ValueError):
    """The bucket has no loadable snapshot, so a rebuild would empty silver."""


def require_replayable_sources(bucket: Bucket) -> list[tuple[str, list[str]]]:
    """:func:`replayable_sources`, refusing a bucket with nothing to replay.

    Replaying zero sources builds a schema-only database, and the swap would put
    it in place of silver and report success (#192). That is never what was
    meant: the bucket path is relative by default, so running from the wrong
    directory, a stale ``BUCKET_PATH`` or an unmounted volume all look like an
    empty bucket. So is one whose sources only hold raw ``pages`` snapshots,
    which is why this asks :func:`replayable_sources` rather than
    ``list_sources``.
    """
    sources = replayable_sources(bucket)
    if not sources:
        raise NothingToReplayError(
            f"refusing to rebuild silver: no source in {bucket!r} has a loadable documents snapshot, "
            "so the rebuild would replace the database with an empty one"
        )
    return sources


@dataclass(frozen=True)
class _Replay:
    """What one rebuild replays, and where it times its phases."""

    bucket: Bucket
    sources: Sequence[tuple[str, list[str]]]
    base_url_for: Callable[[str], str]
    #: The human review decisions to re-apply, as :func:`collect_decisions` returns them.
    decisions: tuple[Sequence[PersonDecision], Sequence[WorkDecision]]
    phases: Phases


def _replay(engine: Engine, plan: _Replay) -> RebuildStats:
    """Build a complete silver database on ``engine`` from the plan's sources in the bucket.

    Each source's load is timed as ``load.<source>``, and every pass after it
    under its own name, and committed when it is done.
    """
    bucket, sources, base_url_for, phases = plan.bucket, plan.sources, plan.base_url_for, plan.phases
    person_decisions, work_decisions = plan.decisions
    if engine.dialect.name != "sqlite":
        # init_db only creates tables on SQLite. Build the staging schema from
        # the models and stamp it at head, so what the swap promotes looks
        # migrated rather than hand-made — the drift test guarantees the two
        # are the same schema.
        Base.metadata.create_all(engine)
        stamp_head(engine)
    factory = init_db(engine)
    with factory() as session:
        replayed = seen = new = 0
        # Loaded once for every source (empty here, as silver starts empty),
        # not once per source (#136).
        caches = load_caches(session)
        for name, run_ids in sources:
            log.info("replaying %s: %d run(s) %s", name, len(run_ids), ", ".join(run_ids))
            records = iter_all_from_bucket(name, run_ids, bucket)
            with phases.phase(f"load.{name}"):
                run = ingest_documents(session, name, base_url_for(name), records, caches)
            if run.status != "completed":
                raise RuntimeError(f"replaying {name} ({', '.join(run_ids)}) failed: {run.error}")
            replayed += 1
            seen += run.records_seen
            new += run.records_new

        # First: it mints the performers a reviewer may have decided on (see persons.namesakes).
        derive_credits(session, phases)
        session.commit()
        with phases.phase("person_decisions"):
            person_applied, person_dropped = _apply_person_decisions(session, person_decisions)
            session.commit()
        with phases.phase("dedupe_persons"):
            deduped = dedupe_persons(session)
            session.commit()
        with phases.phase("work_decisions"):
            work_applied, work_dropped = _apply_work_decisions(session, work_decisions)
            session.commit()
        derived = refresh_derived(session, phases=phases)

    return RebuildStats(
        sources_replayed=replayed,
        records_seen=seen,
        records_new=new,
        persons_auto_linked=deduped.auto,
        person_merges_refused=len(deduped.partition.clustering.refused),
        person_decisions_applied=person_applied,
        person_decisions_dropped=person_dropped,
        work_decisions_applied=work_applied,
        work_decisions_dropped=work_dropped,
        places_linked=derived.places.linked,
        genres_linked=derived.genres.linked,
        ensembles_anchored=derived.ensembles.anchored,
        works_merged=derived.merged.merged,
        work_links=derived.works.links,
        work_entities_linked=derived.work_entities.links,
        concerts=derived.concerts.concerts,
        recordings=derived.recordings.recordings,
    )


def rebuild_silver(
    bucket: Bucket,
    database_url: str,
    schema: str,
    base_url_for: Callable[[str], str] | None = None,
    sources: Sequence[tuple[str, list[str]]] | None = None,
) -> RebuildStats:
    """Rebuild the silver database at ``database_url`` from the bucket.

    On Postgres silver is ``schema``, which the rebuild replaces; SQLite has none.

    Which sources are replayed is the bucket's business (see
    :func:`replayable_sources`). ``base_url_for`` only supplies the ``Source``
    row's ``base_url`` for a source name — the scraper registry and the crawl
    configs both live in packages this one does not depend on, so the caller
    resolves it; the default leaves it empty, as it already is for the bucket
    sources that have neither. ``sources`` is a caller's own
    :func:`require_replayable_sources` result, to spare a second sweep of the
    bucket; by default it is computed here.

    Raises :class:`NothingToReplayError` (a ``ValueError``) before anything is
    touched — no staging area, no manifest — when there is nothing to replay.

    Builds into a staging area and atomically swaps it in; progress and outcome
    land in the target's manifest. The old database is only replaced when every
    replay succeeds — a failure keeps it untouched.
    """
    target = build_target(database_url, schema)
    # Before run_build: a refused rebuild must leave even the manifest alone.
    to_replay = require_replayable_sources(bucket) if sources is None else list(sources)
    if not to_replay:
        raise NothingToReplayError(f"refusing to rebuild silver: no sources to replay from {bucket!r}")

    decisions: tuple[list[PersonDecision], list[WorkDecision]] = ([], [])
    # Ask the target first: connecting to a sqlite URL creates the file, so a
    # first-ever rebuild would leave an empty database beside the real one.
    if target.exists():
        old_engine = get_engine(database_url, schema=schema)
        try:
            if inspect(old_engine).has_table(PersonMatch.__tablename__):
                with Session(old_engine) as old:
                    decisions = collect_decisions(old)
        finally:
            old_engine.dispose()

    def _no_base_url(_name: str) -> str:
        return ""

    resolve = base_url_for if base_url_for is not None else _no_base_url
    plan = _Replay(bucket, to_replay, resolve, decisions, Phases())
    stats = run_build(target, lambda engine: _replay(engine, plan), plan.phases)
    log.info("silver rebuilt at %s: %s", target.describe(), stats)
    return stats
