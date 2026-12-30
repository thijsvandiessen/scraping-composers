"""Rebuild the gold database from silver, applying the curation rules."""

from __future__ import annotations

import logging
from contextlib import AbstractContextManager, nullcontext
from dataclasses import asdict, dataclass, field

from composer_build import BuildTarget, Phases, run_build, schema_read_lock
from composer_models import Base, refresh_composer_programmes
from composer_models.alembic_support import stamp_head
from composer_models.db import pinned_schema, resync_pk_sequence
from sqlalchemy import Connection, Engine, Integer, text
from sqlalchemy.orm import Session

from ._claims import (
    collect_other_literal_claims,
    collect_person_claims,
    collect_teaching_claims,
    collect_work_entities,
    drop_pruned_object_claims,
    insert_claims,
    walk_referenced,
)
from ._copy import (
    copy_concerts,
    copy_entities,
    copy_recordings,
    copy_records,
    copy_sources_and_runs,
    copy_work_entities,
    copy_works_titles_mentions,
)
from ._programmed import add_programmed_works
from ._rule1_config import Rule1Config
from ._selection import GoldBuild
from .quality import GoldQuality, measure

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class PromoteStats(GoldQuality):
    """What a promote did, after the quality of the gold it built."""

    persons_kept: int = 0
    persons_dropped: int = 0
    persons_kept_by_appearances: int = 0
    persons_promoted_by_sitelinks: int = 0
    ensembles_kept: int = 0
    ensembles_dropped: int = 0
    duplicates_collapsed: int = 0
    entities_kept_other: int = 0
    entities_pruned: int = 0
    claims: int = 0
    records: int = 0
    works: int = 0
    work_titles: int = 0
    mentions: int = 0
    work_entities: int = 0
    programmed_works: int = 0  # counted in works too
    concerts: int = 0
    concert_participant_links: int = 0
    unresolved_participant_names: int = 0
    recordings: int = 0
    recording_participant_links: int = 0
    unresolved_recording_participant_names: int = 0


@dataclass(frozen=True)
class PromoteConfig:
    """Per-run knobs of the promotion: the curation rules and their signals.

    Every rule defaults to on; ``promote(silver)`` with no config is the fully
    curated build. ``rule1`` (concert/recording/composer/
    sitelink thresholds, see ``Rule1Config``) only matters while rule 1 is on —
    with rule 1 off every person and ensemble is kept anyway. ``min_referrers``
    only matters while rule 3 is on — with rule 3 off every entity is kept; at
    its default of 1 it reproduces the historical "keep anything referenced"
    behaviour. ``min_programmed_concerts`` is how many concerts an unresolved
    title must be on to get a work of its own (see ``_programmed``); 0 adds none.
    """

    rule1: Rule1Config = field(default_factory=Rule1Config)
    min_referrers: int = 1  # rule 3 threshold: keep entities with >= N distinct referrers
    min_programmed_concerts: int = 2
    drop_unevidenced_persons: bool = True  # rule 1
    collapse_duplicates: bool = True  # rule 2
    prune_unreferenced: bool = True  # rule 3


def promote(
    silver: Session,
    gold: BuildTarget,
    config: PromoteConfig | None = None,
    phases: Phases | None = None,
) -> PromoteStats:
    """Rebuild ``gold`` (see :func:`composer_build.build_target`) from silver.

    Builds into a staging area and atomically swaps it in, so readers never
    see a half-built database. Progress and outcome land in the target's
    manifest.

    ``config`` tunes the run: the sitelink promotion signal and per-rule
    toggles (see ``PromoteConfig``). ``None`` runs the full curation with
    the sitelink signal off.

    The build's phases are timed into ``phases`` and land in the manifest; pass
    the timer a caller already used (for ``refresh_derived``, which every
    caller runs first) to have those in the manifest too.
    """
    cfg = config or PromoteConfig()
    timer = phases if phases is not None else Phases()
    with _silver_read_lock(silver):
        stats = run_build(gold, lambda engine: _build(silver, engine, cfg, timer), timer)
    log.info("gold promoted to %s: %s", gold.describe(), stats)
    return stats


def _silver_read_lock(silver: Session) -> AbstractContextManager[None]:
    """Keep silver from being swapped out while promote reads it.

    Only Postgres needs this. On SQLite the open file keeps the old inode
    alive across a rebuild's file replace, so promote finishes on the silver it
    started with.
    """
    url = silver.get_bind().engine.url
    if url.get_backend_name() != "postgresql":
        return nullcontext()
    return schema_read_lock(url, pinned_schema(silver))


def _stats(build: GoldBuild, quality: GoldQuality) -> PromoteStats:
    return PromoteStats(
        **asdict(quality),
        persons_kept=len(build.kept_roots),
        persons_dropped=len(build.all_persons) - len(build.kept_members),
        persons_kept_by_appearances=len(build.appearance_roots),
        persons_promoted_by_sitelinks=len(build.sitelink_roots - build.evidence_roots),
        ensembles_kept=len(build.kept_ensembles),
        ensembles_dropped=len(build.unevidenced_ensembles),
        duplicates_collapsed=len(build.kept_members) - len(build.kept_roots),
        entities_kept_other=len(build.kept_other),
        entities_pruned=len(build.all_other - build.kept_other),
        claims=len(build.claim_rows),
        records=build.record_count,
        works=build.work_count,
        work_titles=build.title_count,
        mentions=build.mention_count,
        work_entities=build.work_entity_count,
        programmed_works=build.programmed_work_count,
        concerts=build.concert_count,
        concert_participant_links=build.participant_links,
        unresolved_participant_names=len(build.unresolved_names),
        recordings=build.recording_count,
        recording_participant_links=build.recording_participant_links,
        unresolved_recording_participant_names=len(build.recording_unresolved_names),
    )


def _build(silver: Session, engine: Engine, config: PromoteConfig, phases: Phases) -> PromoteStats:
    Base.metadata.create_all(engine)

    build = GoldBuild(silver, config)
    with phases.phase("select_persons"):
        build.select_persons()
    with phases.phase("select_ensembles"):
        build.select_ensembles()
    with engine.begin() as gold:
        with phases.phase("copy.entities"):
            copy_sources_and_runs(build, gold)
            copy_entities(build, gold, build.kept_roots)  # kept person representatives
            referenced = collect_person_claims(build) | collect_work_entities(build)
            walk_referenced(build, referenced)
            collect_teaching_claims(build)
            collect_other_literal_claims(build)
            copy_entities(build, gold, build.kept_other)
            drop_pruned_object_claims(build)
        with phases.phase("copy.records_and_claims"):
            # Records before claims: a claim points at the record asserting it.
            # SQLite never checked that foreign key; Postgres does.
            copy_records(build, gold)
            insert_claims(build, gold)
        with phases.phase("copy.works"):
            copy_works_titles_mentions(build, gold)
            copy_work_entities(build, gold)
        with phases.phase("copy.concerts_and_recordings"):
            copy_concerts(build, gold)
            copy_recordings(build, gold)
        with phases.phase("copy.programmed_works"):
            add_programmed_works(build, gold)
        with phases.phase("copy.programmes"):
            # recomputed rather than copied: mentions now point at canonical persons
            refresh_composer_programmes(gold)
            _resync_sequences(gold)

    if engine.dialect.name == "postgresql":
        # Stamped for the same reason rebuild-silver stamps: so the swapped-in
        # schema reads as migrated rather than hand-made.
        stamp_head(engine)
        with phases.phase("analyze"):
            _analyze(engine)

    with phases.phase("quality"), engine.connect() as gold:
        quality = measure(gold)

    # The engine belongs to the build target, which disposes it as part of the
    # swap; closing it here would pull the file handle out from under it.
    return _stats(build, quality)


def _analyze(engine: Engine) -> None:
    """Give the planner statistics before the swap, not whenever autovacuum
    gets round to it: the first requests against a fresh gold otherwise plan
    blind. Table by table, because a bare ANALYZE covers every schema."""
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            conn.execute(text(f'ANALYZE "{table.name}"'))


def _resync_sequences(gold: Connection) -> None:
    """Move every serial id sequence past the ids copied over from silver.

    Gold keeps silver's integer ids, which bypasses the sequences; on Postgres
    they would stay at 1 and the first insert into a promoted gold would
    collide. A no-op on SQLite.
    """
    for table in Base.metadata.sorted_tables:
        pk = list(table.primary_key.columns)
        if len(pk) == 1 and isinstance(pk[0].type, Integer):
            resync_pk_sequence(gold, table.name, pk[0].name)
