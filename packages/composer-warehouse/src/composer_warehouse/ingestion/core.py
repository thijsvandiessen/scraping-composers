import json
import logging
import re
import uuid
from collections.abc import Iterator
from datetime import datetime

from composer_models import (
    Claim,
    Entity,
    EntityRecord,
    IngestRun,
    RawWorkMention,
    RejectedClaim,
    Source,
    utcnow,
)
from composer_models.person_names import split_person_label
from composer_schema import EntityDocument, WorkMentionDocument, encode_qualifiers, resolve_entity_kind
from sqlalchemy import update
from sqlalchemy.orm import Session

from .entities import (
    clean_person_label,
    flush_entity_timestamps,
    get_or_create_entity,
    is_placeholder_person,
    person_name_columns,
)
from .mentions import (
    add_work_identifiers,
    add_work_title_alias,
    apply_premiere,
    ingest_mention,
    resolve_mention,
)
from .retract import note_statement, retract_shared, retract_superseded
from .state import BOOKKEEPING, ClaimKey, IngestCaches, IngestState, Stated, content_hash, load_state
from .validate import check_claims

log = logging.getLogger(__name__)

COMMIT_BATCH = 1000


def _extract_wikidata_id(url: str | None) -> str | None:
    if not url:
        return None
    if match := re.search(r"wikidata\.org/wiki/(Q\d+)", url):
        return match.group(1)
    return None


class IngestError(Exception):
    """Wraps a mid-run exception and carries the partial record counts."""

    def __init__(self, cause: Exception, seen: int, new: int) -> None:
        super().__init__(str(cause))
        self.cause = cause
        self.seen = seen
        self.new = new


def _ingest_work_mention(state: IngestState, item: WorkMentionDocument, now: datetime) -> None:
    if item.id in state.unflushed_mentions:
        state.settle()
    existing = state.existing_mentions.get(item.id)
    if existing is not None:
        existing_mid, existing_hash = existing
        raw_json = json.dumps(item.raw, ensure_ascii=False)
        new_hash = content_hash(item.title, item.composer, raw_json)
        # language is written on every sighting, outside the hash: a record seen
        # before sources stated one gets it, without re-matching the mention
        values: dict[str, object] = {
            "last_seen_at": now,
            "language": item.language,
        }
        if new_hash != existing_hash:
            values.update(raw_title=item.title, raw_composer=item.composer, raw=raw_json)
            state.existing_mentions[item.id] = (existing_mid, new_hash)

            composer_id: uuid.UUID | None = None
            if item.composer and not is_placeholder_person(item.composer):
                composer_id = get_or_create_entity(
                    state.session, state.caches.entities_by_key, "person", item.composer
                )
                state.seen_entity_ids.add(composer_id)

            result, matched_work_id, features = resolve_mention(state, composer_id, item)
            values.update(
                composer_entity_id=composer_id,
                work_id=matched_work_id,
                match_status=result.status,
                match_score=result.score,
                match_method=result.method,
                candidate_work_id=result.candidate_work_id,
            )
            if matched_work_id is not None:
                add_work_title_alias(state, matched_work_id, item.title, features)
                add_work_identifiers(state, composer_id, matched_work_id, features)
                apply_premiere(state, matched_work_id, item.raw)
        state.session.execute(
            update(RawWorkMention).where(RawWorkMention.id == existing_mid).values(**values)
        )
    else:
        ingest_mention(state, item)
        state.new += 1


def _add_record_claims(
    state: IngestState, record: EntityDocument, stored: EntityRecord | int, entity_id: uuid.UUID
) -> None:
    """Store the record's claims (plus a ``mentioned_in`` provenance claim),
    skipping any already present for this source. Called for brand-new records
    and re-sighted ones alike: the ``existing_claims`` membership check makes
    it a no-op (no write) for any claim already stored, so it's safe to call
    unconditionally on re-sighted records. What the record no longer claims is
    retracted when the batch is written (see :mod:`.retract`).

    ``stored`` is the record's row, or its id when it was written before this
    batch: a new row has no id yet, so its claims get theirs when both are flushed.

    A claim :func:`~.validate.check_claims` refuses (a death before the
    record's own birth date, a date in the future) is stored in
    ``rejected_claims`` with its reason instead, once per source."""
    provenance = {"record_id": stored} if isinstance(stored, int) else {"record": stored}
    mention_url = record.url or state.source.base_url
    mention_key: ClaimKey = (entity_id, "mentioned_in", None, mention_url, None)
    stated = Stated(claims={mention_key})
    if mention_key not in state.existing_claims:
        state.session.add(
            Claim(
                subject_id=entity_id,
                predicate="mentioned_in",
                value=mention_url,
                source_id=state.source.id,
                **provenance,
            )
        )
        state.existing_claims.add(mention_key)
        state.edited_entity_ids.add(entity_id)

    for claim, reason in zip(record.claims, check_claims(record.claims), strict=True):
        if claim.object_kind == "person" and claim.object_label and is_placeholder_person(claim.object_label):
            continue  # "composed by Anonymous" states no composer: there is no one to point at
        object_id = (
            get_or_create_entity(
                state.session,
                state.caches.entities_by_key,
                claim.object_kind,
                claim.object_label,
                claim.object_wikidata_id,
            )
            if claim.object_kind is not None and claim.object_label is not None
            else None
        )
        qualifiers = encode_qualifiers(claim.qualifiers)
        claim_key: ClaimKey = (entity_id, claim.predicate, object_id, claim.value, qualifiers)
        if reason is not None:
            stated.refused.add(claim_key)
            if claim_key not in state.existing_rejections:
                state.session.add(
                    RejectedClaim(
                        subject_id=entity_id,
                        predicate=claim.predicate,
                        object_id=object_id,
                        value=claim.value,
                        qualifiers=qualifiers,
                        reason=reason,
                        source_id=state.source.id,
                        **provenance,
                    )
                )
                state.existing_rejections.add(claim_key)
            continue
        stated.claims.add(claim_key)
        if claim_key not in state.existing_claims:
            state.session.add(
                Claim(
                    subject_id=entity_id,
                    predicate=claim.predicate,
                    object_id=object_id,
                    value=claim.value,
                    qualifiers=qualifiers,
                    source_id=state.source.id,
                    **provenance,
                )
            )
            state.existing_claims.add(claim_key)
            if claim.predicate not in BOOKKEEPING:
                state.edited_entity_ids.add(entity_id)
    note_statement(state, record.id, entity_id, stated)


def _create_entity_record(state: IngestState, record: EntityDocument) -> None:
    wikidata_id = _extract_wikidata_id(record.url)
    # A source's own record for "Anonymous" is kept (bronze stays complete) but
    # attached to no entity, like a record whose entity was never resolved.
    entity_id = (
        None
        if record.kind == "person" and is_placeholder_person(record.name)
        else get_or_create_entity(
            state.session, state.caches.entities_by_key, record.kind, record.name, wikidata_id
        )
    )
    raw_json = json.dumps(record.raw, ensure_ascii=False)
    db_record = EntityRecord(
        source_id=state.source.id,
        entity_id=entity_id,
        external_id=record.id,
        name=record.name,
        language=record.language,
        url=record.url,
        raw=raw_json,
        first_run_id=state.run.id,
        last_run_id=state.run.id,
    )
    state.session.add(db_record)
    state.unflushed_records[record.id] = (db_record, content_hash(record.name, record.url, raw_json))
    state.new += 1
    if entity_id is not None:
        state.seen_entity_ids.add(entity_id)
        state.records_per_entity[entity_id] += 1
        _add_record_claims(state, record, db_record, entity_id)


def _ingest_entity_record(state: IngestState, record: EntityDocument, now: datetime) -> None:
    if record.id in state.unflushed_records:
        state.settle()
    existing = state.existing_records.get(record.id)
    if existing is None:
        _create_entity_record(state, record)
        return
    existing_entity_id = existing.entity_id
    raw_json = json.dumps(record.raw, ensure_ascii=False)
    new_hash = content_hash(record.name, record.url, raw_json)
    # language outside the hash, as for mentions (see _ingest_work_mention)
    values: dict[str, object] = {
        "last_seen_at": now,
        "language": record.language,
    }
    if new_hash != existing.fingerprint:
        values.update(name=record.name, url=record.url, raw=raw_json)
        state.existing_records[record.id] = existing._replace(fingerprint=new_hash, name=record.name)
        # Only for a new name: Wikidata's popularity counts change the payload of
        # nearly every person on every fetch, which is no edit of the person, and
        # rewriting the label then undid another source's better one (#529).
        if existing_entity_id is not None and record.name != existing.name:
            # Cosmetic rename only: dedup_key/id are derived from the label at
            # creation time (see composer_models.normalize.entity_uuid), so
            # updating them here would desync id from dedup_key and break
            # future dedup lookups. This does not fix dedup against a
            # differently-spelled existing entity.
            # A person's new name is cleaned and split as at creation (see
            # get_or_create_entity), so the rename cannot bring back the
            # surname-first form or the markup creation strips.
            cleaned = clean_person_label(record.name) if record.kind == "person" else record.name
            renamed = (
                person_name_columns(split_person_label(cleaned))
                if resolve_entity_kind(record.kind, cleaned) == "person"
                else {"label": record.name}
            )
            state.session.execute(update(Entity).where(Entity.id == existing_entity_id).values(**renamed))
            state.edited_entity_ids.add(existing_entity_id)
            state.caches.renamed_entities.add(existing_entity_id)
    state.session.execute(update(EntityRecord).where(EntityRecord.id == existing.id).values(**values))
    if existing_entity_id is not None:
        state.seen_entity_ids.add(existing_entity_id)
        _add_record_claims(state, record, existing.id, existing_entity_id)


def _flush_batch(state: IngestState, now: datetime) -> None:
    state.settle()
    retract_superseded(state)
    flush_entity_timestamps(state.session, state.seen_entity_ids, state.edited_entity_ids, now)
    state.seen_entity_ids.clear()
    state.edited_entity_ids.clear()
    state.session.commit()
    log.info("progress: %d seen, %d new", state.seen, state.new)


def run_ingest_records(
    session: Session,
    source: Source,
    run: IngestRun,
    records_iter: Iterator[EntityDocument | WorkMentionDocument],
    caches: IngestCaches | None = None,
) -> tuple[int, int]:
    """Core ingest loop driven by execute_run / ingest_documents.

    ``caches`` are cross-source lookups shared with earlier runs in this
    session (see :func:`~.state.load_state`); they are marked stale if the run
    fails, so the next run reloads them.

    Returns (records_seen, records_new).
    """
    state = load_state(session, source, run, caches)
    try:
        for item in records_iter:
            state.seen += 1
            now = utcnow()
            if isinstance(item, WorkMentionDocument):
                _ingest_work_mention(state, item, now)
            else:
                _ingest_entity_record(state, item, now)
            if state.seen % COMMIT_BATCH == 0:
                _flush_batch(state, now)
        state.settle()
        retract_superseded(state)
        retract_shared(state)
    except Exception as exc:
        state.caches.stale = True
        try:
            flush_entity_timestamps(session, state.seen_entity_ids, state.edited_entity_ids, utcnow())
            session.commit()
        except Exception:
            session.rollback()
        raise IngestError(exc, state.seen, state.new) from exc

    if state.seen_entity_ids or state.edited_entity_ids:
        flush_entity_timestamps(session, state.seen_entity_ids, state.edited_entity_ids, utcnow())
    if state.retracted:
        log.info("%d superseded claims retracted", state.retracted)

    return state.seen, state.new
