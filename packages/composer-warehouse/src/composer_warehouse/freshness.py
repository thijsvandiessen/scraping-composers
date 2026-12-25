"""Whether silver's derived state still matches what it was derived from.

Refreshing the derived state takes minutes, and most promotes follow a
``rebuild-silver`` that has just done it. So a refresh leaves a fingerprint
behind (:class:`~composer_models.DerivedState`), and a later caller that
computes the same one can skip the work.

The fingerprint is read from the database, so no writer has to remember to
invalidate it. It covers everything that changes silver outside the passes:

- a load, through its ``ingest_runs`` row;
- a person link or a reviewer's decision, through ``person_matches`` and the
  entities' canonical links;
- a work match, a review or a rematch, through each mention's work and status;
- a change to the code, through a hash of the packages that define the passes.

Rows edited by hand in SQL, in a column not listed here, are not noticed.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import composer_models
import composer_schema
from composer_models import DerivedState, Entity, IngestRun, PersonMatch, RawWorkMention
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

_READ_BATCH = 10_000


def _code_fingerprint() -> str:
    """A hash of every source file the derivation passes are made of."""
    digest = hashlib.sha256()
    for module_file in (__file__, composer_models.__file__, composer_schema.__file__):
        package = Path(module_file).parent
        for path in sorted(package.rglob("*")):
            if path.is_file() and path.suffix != ".pyc":
                digest.update(str(path.relative_to(package)).encode())
                digest.update(path.read_bytes())
    return digest.hexdigest()


#: Taken when the code is loaded: a rebuild runs for an hour, and a checkout
#: updated meanwhile is not the code that did the work.
_CODE = _code_fingerprint()


def _fingerprint(session: Session) -> str | None:
    """What the derived state would be computed from now, or None while a load is
    still adding to it."""
    if session.scalar(select(IngestRun.id).where(IngestRun.status == "running").limit(1)) is not None:
        return None
    digest = hashlib.sha256(_CODE.encode())
    for statement in (
        select(IngestRun.id, IngestRun.source_id, IngestRun.status, IngestRun.finished_at).order_by(
            IngestRun.id
        ),
        select(
            PersonMatch.id, PersonMatch.entity_id, PersonMatch.canonical_entity_id, PersonMatch.status
        ).order_by(PersonMatch.id),
        select(Entity.id, Entity.canonical_entity_id)
        .where(Entity.canonical_entity_id.is_not(None))
        .order_by(Entity.id),
        select(RawWorkMention.id, RawWorkMention.work_id, RawWorkMention.match_status).order_by(
            RawWorkMention.id
        ),
    ):
        digest.update(b"\x00table\x00")
        for row in session.execute(statement.execution_options(yield_per=_READ_BATCH)):
            digest.update("\x1f".join(map(str, row)).encode())
            digest.update(b"\x1e")
    return digest.hexdigest()


def derived_is_current(session: Session) -> bool:
    """Whether nothing the derivation passes read has changed since they last ran."""
    stored = session.scalar(select(DerivedState.fingerprint))
    return stored is not None and stored == _fingerprint(session)


def forget_derived(session: Session) -> None:
    """Mark the derived state as unknown, before it is rewritten; commits."""
    session.execute(delete(DerivedState))
    session.commit()


def record_derived(session: Session) -> None:
    """Mark the derived state as computed from what silver holds now; commits."""
    fingerprint = _fingerprint(session)
    if fingerprint is not None:
        session.add(DerivedState(fingerprint=fingerprint))
    session.commit()
