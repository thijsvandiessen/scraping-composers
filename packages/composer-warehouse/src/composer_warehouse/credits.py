"""The performance credits the person dedupe reads as evidence.

``dedupe_persons`` weighs what a person performed (:mod:`.persons.performing`),
and those credits exist only once the concerts and recordings are derived. Both
derivations read nothing but the loaded mentions and entities, so they can run
before the persons are linked. ``refresh_derived`` runs them again afterwards,
which gives the same rows.
"""

from composer_build import Phases, timed
from sqlalchemy.orm import Session

from .concerts import derive_concerts
from .recordings import derive_recordings


def derive_credits(session: Session, phases: Phases | None = None) -> None:
    """Derive the concerts and recordings, for :func:`~.persons.dedupe_persons` to read.

    The caller commits.
    """
    with timed(phases, "credits.concerts"):
        derive_concerts(session)
    with timed(phases, "credits.recordings"):
        derive_recordings(session)
