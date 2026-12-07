"""Per-run ingest state: preloaded caches and progress counters.

All lookups the per-record loop needs are loaded up front so ingesting a
record touches no queries; the caches are kept in sync as rows are added.
"""

import hashlib
import uuid
from dataclasses import dataclass, field

from composer_models import (
    Claim,
    Entity,
    EntityRecord,
    IngestRun,
    RawWorkMention,
    RejectedClaim,
    Source,
    Work,
    WorkIdentifier,
    WorkTitle,
)
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..works import WorkCandidates, load_candidates


def content_hash(*parts: str | None) -> str:
    """A cheap fingerprint of a record's content fields.

    Lets the per-record loop detect whether a re-sighted row's content
    actually changed by comparing against this hash (cached in
    :class:`IngestState`) instead of holding the full field values in memory.
    """
    return hashlib.sha256("\x00".join(p or "" for p in parts).encode()).hexdigest()


@dataclass
class IngestState:
    session: Session
    source: Source
    run: IngestRun
    # external_id -> (record id, entity id, content hash) for this source
    existing_records: dict[str, tuple[int, uuid.UUID | None, str]]
    # (kind, dedup key) -> entity id, across all sources
    entities_by_key: dict[tuple[str, str], uuid.UUID]
    # (subject, predicate, object, value, qualifiers) claims already stored for
    # this source; qualifiers in their stored (encoded) form
    existing_claims: set[tuple[uuid.UUID, str, uuid.UUID | None, str | None, str | None]]
    # external_id -> (mention id, content hash) for this source
    existing_mentions: dict[str, tuple[int, str]]
    # (work id, title key) aliases already stored for this source
    existing_work_titles: set[tuple[uuid.UUID, str]]
    # Candidate works grouped by canonical composer, so the matcher only
    # compares within one composer's catalogue, however many entities that
    # composer is filed under. Refreshed as works are created, or gain an
    # identifier, during the run.
    work_candidates: WorkCandidates
    # (subject, predicate, object, value, qualifiers) claims of this source
    # already refused (see .validate), so a re-sighted record's refusal is
    # stored once
    existing_rejections: set[tuple[uuid.UUID, str, uuid.UUID | None, str | None, str | None]] = field(
        default_factory=set[tuple[uuid.UUID, str, uuid.UUID | None, str | None, str | None]]
    )
    # (work id, scheme, value) identifiers already stored for this source
    existing_work_identifiers: set[tuple[uuid.UUID, str, str]] = field(
        default_factory=set[tuple[uuid.UUID, str, str]]
    )
    # work id -> the premiere date it carries, for works that carry one
    work_premieres: dict[uuid.UUID, str] = field(default_factory=dict[uuid.UUID, str])
    seen: int = 0
    new: int = 0
    seen_entity_ids: set[uuid.UUID] = field(default_factory=set[uuid.UUID])
    edited_entity_ids: set[uuid.UUID] = field(default_factory=set[uuid.UUID])


def load_state(session: Session, source: Source, run: IngestRun) -> IngestState:
    """Preload existing keys so the per-record loop needs no queries."""
    existing_records = {
        ext: (rid, entity_id, content_hash(name, url, raw))
        for ext, rid, entity_id, name, url, raw in session.execute(
            select(
                EntityRecord.external_id,
                EntityRecord.id,
                EntityRecord.entity_id,
                EntityRecord.name,
                EntityRecord.url,
                EntityRecord.raw,
            ).where(EntityRecord.source_id == source.id)
        )
    }
    entities_by_key = {
        (kind, key): entity_id
        for kind, key, entity_id in session.execute(select(Entity.kind, Entity.dedup_key, Entity.id))
    }
    # Unpacked into plain tuples: the ingest adds tuples to these sets and
    # tests membership with them.
    existing_claims = {
        (subject, predicate, obj, value, qualifiers)
        for subject, predicate, obj, value, qualifiers in session.execute(
            select(Claim.subject_id, Claim.predicate, Claim.object_id, Claim.value, Claim.qualifiers).where(
                Claim.source_id == source.id
            )
        )
    }
    existing_rejections = {
        (subject, predicate, obj, value, qualifiers)
        for subject, predicate, obj, value, qualifiers in session.execute(
            select(
                RejectedClaim.subject_id,
                RejectedClaim.predicate,
                RejectedClaim.object_id,
                RejectedClaim.value,
                RejectedClaim.qualifiers,
            ).where(RejectedClaim.source_id == source.id)
        )
    }
    existing_mentions = {
        ext: (mid, content_hash(title, composer, raw))
        for ext, mid, title, composer, raw in session.execute(
            select(
                RawWorkMention.external_id,
                RawWorkMention.id,
                RawWorkMention.raw_title,
                RawWorkMention.raw_composer,
                RawWorkMention.raw,
            ).where(RawWorkMention.source_id == source.id)
        )
    }
    existing_work_titles = {
        (work_id, title_key)
        for work_id, title_key in session.execute(
            select(WorkTitle.work_id, WorkTitle.title_key).where(WorkTitle.source_id == source.id)
        )
    }
    existing_work_identifiers = {
        (work_id, scheme, value)
        for work_id, scheme, value in session.execute(
            select(WorkIdentifier.work_id, WorkIdentifier.scheme, WorkIdentifier.value).where(
                WorkIdentifier.source_id == source.id
            )
        )
    }
    work_premieres: dict[uuid.UUID, str] = {
        work_id: date
        for work_id, date in session.execute(select(Work.id, Work.premiere_date))
        if date is not None
    }

    return IngestState(
        session=session,
        source=source,
        run=run,
        existing_records=existing_records,
        entities_by_key=entities_by_key,
        existing_claims=existing_claims,
        existing_mentions=existing_mentions,
        existing_work_titles=existing_work_titles,
        work_candidates=load_candidates(session),
        existing_rejections=existing_rejections,
        existing_work_identifiers=existing_work_identifiers,
        work_premieres=work_premieres,
    )
