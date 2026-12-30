import argparse
from dataclasses import dataclass

from composer_bronze import LocalBucket
from composer_models import (
    Claim,
    ConcertParticipant,
    Entity,
    EntityRecord,
    IngestRun,
    PersonMatch,
    RawWorkMention,
    RecordingParticipant,
    Source,
    Work,
    WorkTitle,
)
from composer_models.db import init_db
from composer_models.normalize import dedup_key, wikidata_id
from composer_warehouse.ingestion import unconfirmed_counts
from composer_warehouse.rebuild import replayable_sources
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, aliased

from .from_settings import silver_engine


def _ensemble_appearances(session: Session) -> dict[object, int]:
    """Concerts + recordings each ensemble is credited on, as of the last derive."""
    counts: dict[object, int] = {}
    for participant, event in (
        (ConcertParticipant.entity_id, ConcertParticipant.concert_id),
        (RecordingParticipant.entity_id, RecordingParticipant.recording_id),
    ):
        rows = session.execute(
            select(participant, func.count(func.distinct(event)))
            .join(Entity, Entity.id == participant)
            .where(Entity.kind == "ensemble")
            .group_by(participant)
        )
        for entity_id, count in rows:
            counts[entity_id] = counts.get(entity_id, 0) + count
    return counts


def cmd_ensembles(args: argparse.Namespace) -> int:
    """Ensembles, most credited first; ``--unanchored`` keeps the ones no
    Wikidata ensemble accounts for (see ``anchor-ensembles``)."""
    engine = silver_engine(args.database_url)
    session_factory = init_db(engine)
    with session_factory() as session:
        appearances = _ensemble_appearances(session)
        rows = session.execute(
            select(Entity.id, Entity.label, Entity.dedup_key, Entity.canonical_entity_id).where(
                Entity.kind == "ensemble"
            )
        )
        ensembles = [(entity_id, label, key, canonical) for entity_id, label, key, canonical in rows]
        labels = {entity_id: label for entity_id, label, _, _ in ensembles}
        listed = [
            (
                appearances.get(entity_id, 0),
                label,
                wikidata_id(key),
                labels.get(canonical) if canonical else None,
            )
            for entity_id, label, key, canonical in ensembles
            if not args.unanchored or (wikidata_id(key) is None and canonical is None)
        ]
    listed.sort(key=lambda row: (-row[0], row[1]))
    for count, label, qid, anchor_label in listed[: args.limit]:
        where = qid or (f"→ {anchor_label}" if anchor_label else "unanchored")
        print(f"{count:>6}  {label}  [{where}]")
    print(f"{len(listed)} ensemble(s){' unanchored' if args.unanchored else ''}")
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    engine = silver_engine(args.database_url)
    session_factory = init_db(engine)
    with session_factory() as session:
        entities = session.scalar(select(func.count(Entity.id)))
        records = session.scalar(select(func.count(EntityRecord.id)))
        claims = session.scalar(select(func.count(Claim.id)))
        print(f"entities (deduplicated): {entities}")
        per_kind = session.execute(
            select(Entity.kind, func.count(Entity.id)).group_by(Entity.kind).order_by(Entity.kind)
        ).all()
        for kind, count in per_kind:
            print(f"  {kind}: {count}")
        print(f"claims:                  {claims}")
        print(f"source records:          {records}")
        per_source = session.execute(
            select(Source.name, func.count(EntityRecord.id))
            .join(EntityRecord, EntityRecord.source_id == Source.id)
            .group_by(Source.name)
        ).all()
        for name, count in per_source:
            print(f"  {name}: {count}")
        loaded = set(session.scalars(select(Source.name)))
        waiting = [
            name for name, _ in replayable_sources(LocalBucket(args.bucket_path)) if name not in loaded
        ]
        if waiting:
            print(f"in the bucket, never loaded: {', '.join(waiting)}")

        works = session.scalar(select(func.count(Work.id)))
        titles = session.scalar(select(func.count(WorkTitle.id)))
        mentions = session.scalar(select(func.count(RawWorkMention.id)))
        print(f"works (resolved):        {works}")
        print(f"work titles (aliases):   {titles}")
        print(f"work mentions:           {mentions}")
        by_status = session.execute(
            select(RawWorkMention.match_status, func.count(RawWorkMention.id))
            .group_by(RawWorkMention.match_status)
            .order_by(RawWorkMention.match_status)
        ).all()
        for status, count in by_status:
            print(f"  {status}: {count}")

        linked = session.scalar(select(func.count(Entity.id)).where(Entity.canonical_entity_id.is_not(None)))
        to_review = session.scalar(
            select(func.count(PersonMatch.id)).where(PersonMatch.status == "needs_review")
        )
        print(f"person duplicates linked: {linked}")
        print(f"person matches to review: {to_review}")
    return 0


EntityClaims = list[tuple[Entity, list[tuple[str, str | None, str | None, str, int | None]]]]


@dataclass(frozen=True)
class ClaimFilters:
    """Optional narrowing of an ``entity_claims`` listing."""

    kind: str | None = None
    predicate: str | None = None
    source: str | None = None
    limit: int = 10


def entity_claims(session: Session, name: str, filters: ClaimFilters | None = None) -> EntityClaims:
    """For each entity matching ``name`` (exact dedup key or label substring),
    its outgoing claims as (predicate, value, object_label, source_name,
    record_id). The ingest already collapses identical assertions per source,
    so competing values for a predicate line up one row per source that made
    them — the basis for deciding which to trust."""
    filters = filters or ClaimFilters()
    query = select(Entity).where(or_(Entity.dedup_key == dedup_key(name), Entity.label.ilike(f"%{name}%")))
    if filters.kind is not None:
        query = query.where(Entity.kind == filters.kind)
    entities = session.scalars(query.order_by(Entity.kind, Entity.label).limit(filters.limit)).all()

    obj = aliased(Entity)
    results: EntityClaims = []
    for entity in entities:
        claims = (
            select(Claim.predicate, Claim.value, obj.label, Source.name, Claim.record_id)
            .join(Source, Source.id == Claim.source_id)
            .outerjoin(obj, obj.id == Claim.object_id)
            .where(Claim.subject_id == entity.id)
            .order_by(Claim.predicate, Source.name, Claim.value)
        )
        if filters.predicate is not None:
            claims = claims.where(Claim.predicate == filters.predicate)
        if filters.source is not None:
            claims = claims.where(Source.name == filters.source)
        results.append((entity, list(session.execute(claims))))
    return results


def cmd_claims(args: argparse.Namespace) -> int:
    engine = silver_engine(args.database_url)
    session_factory = init_db(engine)
    with session_factory() as session:
        results = entity_claims(
            session,
            args.name,
            ClaimFilters(kind=args.kind, predicate=args.predicate, source=args.source, limit=args.limit),
        )
    if not results:
        print(f"no entity matching {args.name!r}")
        return 1
    for entity, rows in results:
        print(f"\nentity {entity.id}: {entity.label} ({entity.kind})")
        if not rows:
            print("  (no matching claims)")
        current = None
        for predicate, value, object_label, source_name, record_id in rows:
            if predicate != current:
                print(f"  {predicate}:")
                current = predicate
            shown = object_label if object_label is not None else (value or "")
            print(f"    {shown:<34} {source_name:<14} record={record_id}")
    return 0


def cmd_runs(args: argparse.Namespace) -> int:
    engine = silver_engine(args.database_url)
    session_factory = init_db(engine)
    with session_factory() as session:
        runs = session.execute(
            select(IngestRun, Source.name)
            .join(Source)
            .order_by(IngestRun.started_at.desc())
            .limit(args.limit)
        ).all()
        if not runs:
            print("no ingest runs yet")
            return 0
        header = f"{'id':>4}  {'source':<10} {'status':<10} {'started (UTC)':<20} {'took':>8}"
        print(f"{header} {'seen':>7} {'new':>7}")
        for run, source_name in runs:
            started = run.started_at.strftime("%Y-%m-%d %H:%M:%S")
            took = (
                "-"
                if run.finished_at is None
                else f"{(run.finished_at - run.started_at).total_seconds():.1f}s"
            )
            print(
                f"{run.id:>4}  {source_name:<10} {run.status:<10} {started:<20} {took:>8}"
                f" {run.records_seen:>7} {run.records_new:>7}"
            )
            if run.error:
                print(f"      error: {run.error}")
        unconfirmed = unconfirmed_counts(session)
        if unconfirmed:
            print(
                "\nunconfirmed rows (only seen by failed runs; a completed run that sees them confirms them):"
            )
            for source_name, (records, mentions) in unconfirmed.items():
                print(f"  {source_name:<24} {records:>7} records {mentions:>7} mentions")
    return 0
