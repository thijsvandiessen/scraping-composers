"""Per-run ingest state: preloaded caches and progress counters.

All lookups the per-record loop needs are loaded up front so ingesting a
record touches no queries; the caches are kept in sync as rows are added.

The lookups that span every source (:class:`IngestCaches`) cost one scan of
the entities and works tables, re-reading each work's title. A caller that
ingests several sources back to back (``rebuild_silver``) loads them once and
passes them to every run instead of paying that per source (#136).
"""

import hashlib
import uuid
from collections import Counter
from dataclasses import dataclass, field
from typing import NamedTuple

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
from composer_schema.ontology import Theme, predicates_in
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..works import (
    Candidate,
    MatchMemory,
    WorkCandidates,
    candidate_rows,
    load_candidates,
    works_by_composers,
)

#: Predicates that say how a source files an entity, not what is true of it. A
#: new value is stored but is no edit of the entity (its ``last_edited_at``):
#: Wikidata's counts change for nearly every person between two fetches (#529).
BOOKKEEPING = predicates_in(Theme.BOOKKEEPING)

#: (subject, predicate, object, value, qualifiers); qualifiers in their stored
#: (encoded) form.
type ClaimKey = tuple[uuid.UUID, str, uuid.UUID | None, str | None, str | None]


class ExistingRecord(NamedTuple):
    """A stored entity record, as the per-record loop needs to know it."""

    id: int
    entity_id: uuid.UUID | None
    fingerprint: str  # its content_hash
    name: str


@dataclass(frozen=True)
class Stated:
    """The claims one version of a record makes, split as ingest stores them."""

    claims: set[ClaimKey] = field(default_factory=set[ClaimKey])
    refused: set[ClaimKey] = field(default_factory=set[ClaimKey])

    def of(self, model: type[Claim | RejectedClaim]) -> set[ClaimKey]:
        return self.claims if model is Claim else self.refused


def content_hash(*parts: str | None) -> str:
    """A cheap fingerprint of a record's content fields.

    Lets the per-record loop detect whether a re-sighted row's content
    actually changed by comparing against this hash (cached in
    :class:`IngestState`) instead of holding the full field values in memory.
    """
    return hashlib.sha256("\x00".join(p or "" for p in parts).encode()).hexdigest()


@dataclass
class IngestCaches:
    """The lookups an ingest run needs across all sources, kept in step with
    the database as the run adds rows, so one load can serve several runs in a
    row (see :func:`load_caches`).

    The entity keys and premieres are updated as exactly what is written. A
    work's candidate features are not: within a run they come from the mention
    that created or extended it (raw catalogue fields included), while a fresh
    load re-reads them from the stored title, composer label and identifiers.
    So the run notes which works it touched and which entities it renamed, and
    :meth:`sync` re-reads just those works before the next run, leaving the
    caches as a fresh load would build them.
    """

    # (kind, dedup key) -> entity id
    entities_by_key: dict[tuple[str, str], uuid.UUID]
    # Candidate works grouped by canonical composer, so the matcher only
    # compares within one composer's catalogue, however many entities that
    # composer is filed under. Refreshed as works are created, or gain an
    # identifier, during the run.
    work_candidates: WorkCandidates
    # work id -> the premiere date it carries, for works that carry one
    work_premieres: dict[uuid.UUID, str]
    # works whose candidate features the run created or extended
    touched_works: set[uuid.UUID] = field(default_factory=set[uuid.UUID])
    # entities whose label the run changed (their works read differently)
    renamed_entities: set[uuid.UUID] = field(default_factory=set[uuid.UUID])
    # set when a run fails: what it rolled back may still be cached
    stale: bool = False

    def sync(self, session: Session) -> None:
        """Bring the caches up to date with what the last run wrote: re-read
        the candidate features of the works it touched, as a fresh load would
        read them, or, after a failed run, reload everything."""
        if self.stale:
            fresh = load_caches(session)
            self.entities_by_key = fresh.entities_by_key
            self.work_candidates = fresh.work_candidates
            self.work_premieres = fresh.work_premieres
            self.touched_works.clear()
            self.renamed_entities.clear()
            self.stale = False
            return
        work_ids = self.touched_works | works_by_composers(session, self.renamed_entities)
        self.touched_works.clear()
        self.renamed_entities.clear()
        if not work_ids:
            return
        fresh = {
            work_id: (composer_id, features)
            for work_id, composer_id, features in candidate_rows(session, work_ids)
        }
        for key in {self.work_candidates.key(composer_id) for composer_id, _ in fresh.values()}:
            group = self.work_candidates.groups.get(key, [])
            for i, candidate in enumerate(group):
                if candidate.work_id in fresh:
                    group[i] = Candidate(candidate.work_id, fresh[candidate.work_id][1])


def load_caches(session: Session) -> IngestCaches:
    """The cross-source lookups, read from the database."""
    return IngestCaches(
        entities_by_key={
            (kind, key): entity_id
            for kind, key, entity_id in session.execute(select(Entity.kind, Entity.dedup_key, Entity.id))
        },
        work_candidates=load_candidates(session),
        work_premieres={
            work_id: date
            for work_id, date in session.execute(select(Work.id, Work.premiere_date))
            if date is not None
        },
    )


@dataclass
class IngestState:
    session: Session
    source: Source
    run: IngestRun
    # external_id -> what is stored of the record, for this source
    existing_records: dict[str, ExistingRecord]
    # claims already stored for this source
    existing_claims: set[ClaimKey]
    # external_id -> (mention id, content hash) for this source
    existing_mentions: dict[str, tuple[int, str]]
    # (work id, title key) aliases already stored for this source
    existing_work_titles: set[tuple[uuid.UUID, str]]
    # The lookups across all sources; possibly shared with earlier runs.
    caches: IngestCaches
    # The title searches this run has made, so a repeated title is not searched
    # for from scratch
    matches: MatchMemory = field(default_factory=MatchMemory)
    # claims of this source already refused (see .validate), so a re-sighted
    # record's refusal is stored once
    existing_rejections: set[ClaimKey] = field(default_factory=set[ClaimKey])
    # (work id, scheme, value) identifiers already stored for this source
    existing_work_identifiers: set[tuple[uuid.UUID, str, str]] = field(
        default_factory=set[tuple[uuid.UUID, str, str]]
    )
    # How many records of this source each entity has, those of this run included
    records_per_entity: Counter[uuid.UUID] = field(default_factory=Counter[uuid.UUID])
    # What .retract needs: what each record re-sighted in this batch says now, ...
    restated: dict[str, Stated] = field(default_factory=dict[str, Stated])
    # ... what each record seen this run says now, for the entities with several,
    shared_statements: dict[uuid.UUID, dict[str, Stated]] = field(
        default_factory=dict[uuid.UUID, dict[str, Stated]]
    )
    # ... and those entities' claims (by table and id) whose record dropped them.
    shared_superseded: dict[tuple[type[Claim | RejectedClaim], int], ClaimKey] = field(
        default_factory=dict[tuple[type[Claim | RejectedClaim], int], ClaimKey]
    )
    # external_id -> (row, content hash) for the rows this batch added, which
    # have no id until they are flushed (see :meth:`settle`)
    unflushed_records: dict[str, tuple[EntityRecord, str]] = field(
        default_factory=dict[str, tuple[EntityRecord, str]]
    )
    unflushed_mentions: dict[str, tuple[RawWorkMention, str]] = field(
        default_factory=dict[str, tuple[RawWorkMention, str]]
    )
    seen: int = 0
    new: int = 0
    retracted: int = 0
    seen_entity_ids: set[uuid.UUID] = field(default_factory=set[uuid.UUID])
    edited_entity_ids: set[uuid.UUID] = field(default_factory=set[uuid.UUID])

    def settle(self) -> None:
        """Write the rows added since the last call in one go, and know them by
        the ids that gives them.

        Flushing every new row on its own to learn its id was up to 30% of a
        load (#386). Only a batch's worth of rows is held, as they carry their
        raw payload.
        """
        self.session.flush()
        for external_id, (record, fingerprint) in self.unflushed_records.items():
            self.existing_records[external_id] = ExistingRecord(
                record.id, record.entity_id, fingerprint, record.name
            )
        for external_id, (mention, fingerprint) in self.unflushed_mentions.items():
            self.existing_mentions[external_id] = (mention.id, fingerprint)
        self.unflushed_records.clear()
        self.unflushed_mentions.clear()


def load_state(
    session: Session, source: Source, run: IngestRun, caches: IngestCaches | None = None
) -> IngestState:
    """Preload existing keys so the per-record loop needs no queries.

    ``caches`` are the cross-source lookups an earlier run in this session left
    behind; they are brought up to date (or, after a failed run, reloaded)
    rather than read again. Without them they are loaded here.
    """
    if caches is None:
        caches = load_caches(session)
    else:
        caches.sync(session)
    existing_records = {
        ext: ExistingRecord(rid, entity_id, content_hash(name, url, raw), name)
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
    return IngestState(
        session=session,
        source=source,
        run=run,
        existing_records=existing_records,
        records_per_entity=Counter(
            record.entity_id for record in existing_records.values() if record.entity_id is not None
        ),
        existing_claims=existing_claims,
        existing_mentions=existing_mentions,
        existing_work_titles=existing_work_titles,
        existing_rejections=existing_rejections,
        existing_work_identifiers=existing_work_identifiers,
        caches=caches,
    )
