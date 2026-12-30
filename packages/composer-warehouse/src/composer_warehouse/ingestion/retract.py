"""Retraction: a re-sighted record's superseded claims leave silver (#531).

A source's record replaces what the same record said before, so a claim it no
longer makes is no longer that source's claim: a ``statement_count`` restated
with a new number, a birthplace now keyed on its QID instead of its name.
Without this only a rebuild from compacted bronze removed them, and silver
loaded incrementally kept every version side by side.

A claim is stored once per source, under the first record that made it, so
another record of the same entity may still be making it. The records of an
entity that has several are therefore judged together, at the end of the run: a
claim one of them still makes moves to that record, and a claim is only deleted
when the run has seen all of them and none makes it. A run that saw only some,
such as a ``--max-pages`` one, leaves it.
"""

import uuid

from composer_models import Claim, RejectedClaim
from sqlalchemy import delete, select, update

from .state import BOOKKEEPING, ClaimKey, IngestState, Stated


def note_statement(state: IngestState, external_id: str, entity_id: uuid.UUID, stated: Stated) -> None:
    """Remember what a record says now, in place of what it said before."""
    if external_id in state.existing_records:  # new records have nothing to retract
        state.restated[external_id] = stated
    if state.records_per_entity[entity_id] > 1:
        state.shared_statements.setdefault(entity_id, {})[external_id] = stated


def retract_superseded(state: IngestState) -> None:
    """Delete the claims the records re-sighted in this batch no longer make.

    Those of an entity with more records in this source are set aside for
    :func:`retract_shared`. Call after :meth:`~.state.IngestState.settle`.
    """
    if not state.restated:
        return
    restated = {
        record.id: (record.entity_id, stated)
        for external_id, stated in state.restated.items()
        if (record := state.existing_records[external_id]).entity_id is not None
    }
    subjects = {entity_id for entity_id, _ in restated.values()}
    for model in (Claim, RejectedClaim):
        superseded: list[int] = []
        # By subject, which is indexed; record_id is not.
        for claim_id, record_id, subject, predicate, object_id, value, qualifiers in state.session.execute(
            select(
                model.id,
                model.record_id,
                model.subject_id,
                model.predicate,
                model.object_id,
                model.value,
                model.qualifiers,
            ).where(model.subject_id.in_(subjects), model.source_id == state.source.id)
        ):
            if record_id not in restated:
                continue
            key: ClaimKey = (subject, predicate, object_id, value, qualifiers)
            if key in restated[record_id][1].of(model):
                continue
            if state.records_per_entity[subject] > 1:
                state.shared_superseded[model, claim_id] = key
            else:
                superseded.append(claim_id)
                _forget(state, model, key)
        _delete(state, model, superseded)
    state.restated.clear()


def retract_shared(state: IngestState) -> None:
    """Settle the claims set aside by :func:`retract_superseded`, now that every
    record of the run is known."""
    for model in (Claim, RejectedClaim):
        superseded: list[int] = []
        for (claim_model, claim_id), key in state.shared_superseded.items():
            if claim_model is not model:
                continue
            statements = state.shared_statements.get(key[0], {})
            still = next((ext for ext, stated in statements.items() if key in stated.of(model)), None)
            if still is not None:
                state.session.execute(
                    update(model)
                    .where(model.id == claim_id)
                    .values(record_id=state.existing_records[still].id)
                    .execution_options(synchronize_session=False)
                )
            elif len(statements) == state.records_per_entity[key[0]]:
                superseded.append(claim_id)
                _forget(state, model, key)
        _delete(state, model, superseded)
    state.shared_superseded.clear()


def _forget(state: IngestState, model: type[Claim | RejectedClaim], key: ClaimKey) -> None:
    if model is Claim:
        state.existing_claims.discard(key)
        if key[1] not in BOOKKEEPING:
            state.edited_entity_ids.add(key[0])
    else:
        state.existing_rejections.discard(key)


#: Bound parameters per DELETE, well inside every backend's limit.
_DELETE_BATCH = 1000


def _delete(state: IngestState, model: type[Claim | RejectedClaim], claim_ids: list[int]) -> None:
    for start in range(0, len(claim_ids), _DELETE_BATCH):
        state.session.execute(
            delete(model)
            .where(model.id.in_(claim_ids[start : start + _DELETE_BATCH]))
            .execution_options(synchronize_session=False)
        )
    state.retracted += len(claim_ids)
