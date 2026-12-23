"""What a person conducted, as evidence for which Wikidata conductor they are.

A concert or recording source credits "Claudio Abbado, conductor" and nothing
else: no dates, no id. The model then has only the name to go on, and leaves
the pair with Wikidata's Claudio Abbado just under the auto threshold (0.961).
But the credits do say two things the name doesn't: that this person conducts,
and when. An item Wikidata calls a conductor, alive at every one of those
concerts, is a much better match than the name alone (:class:`CreditFit`).

Only conductors are read. Wikidata's items here are composers and conductors
(``wikidata.query.OCCUPATIONS``), so a violinist's or a tenor's name can only
ever hit a composer who happens to share it: of the soloists whose name hit one
item and whose concerts could be checked, about one in ten had played outside
that item's lifetime ("Carlo Bergonzi", tenor, against the luthier who died in
1747). None of the 231 conductors this accepts by date did.

The credits come from the derived concert and recording tables, so those have
to be derived first (:func:`composer_warehouse.credits.derive_credits`).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from enum import IntEnum

from composer_models import (
    Claim,
    Concert,
    ConcertParticipant,
    Entity,
    Recording,
    RecordingParticipant,
    Source,
)
from sqlalchemy import func, select
from sqlalchemy.orm import Session, aliased

from .corpus import PersonRecord

CONDUCTOR = "conductor"
WIKIDATA_SOURCE = "wikidata"

MIN_AGE = 10
"""Nobody conducts younger than this. Lorin Maazel led the New York
Philharmonic at twelve."""

RECORDING_ERA = 1900
"""Someone who died before this made no recordings."""


class CreditFit(IntEnum):
    """How well a person's credits fit an item, as a conductor."""

    NONE = 0
    """Not mostly a conductor, not an item Wikidata calls one, or a credit
    outside the item's lifetime. An item without a birth year fits nothing."""

    PLAUSIBLE = 1
    """Conducted recordings only, and could have made them. A release date says
    little about when someone lived, since reissues follow for decades."""

    DATED = 2
    """Alive, and at least :data:`MIN_AGE`, at every concert they conducted."""


@dataclass
class Credits:
    """One person's concert and recording credits, ensembles left out."""

    conducted: int = 0
    other: int = 0
    concert_years: set[int] = field(default_factory=set[int])
    """The years of the concerts they conducted."""
    release_years: set[int] = field(default_factory=set[int])

    @property
    def mostly_conducts(self) -> bool:
        return self.conducted > self.other


@dataclass(frozen=True)
class Performing:
    """Who conducted what, and which entities Wikidata calls a conductor."""

    credits: dict[uuid.UUID, Credits] = field(default_factory=dict[uuid.UUID, Credits])
    conductors: frozenset[uuid.UUID] = frozenset()

    def fit(self, record: PersonRecord, item: PersonRecord) -> CreditFit:
        """How ``record``'s credits fit ``item``, an entity with a QID."""
        credits = self.credits.get(record.entity_id)
        if credits is None or not credits.mostly_conducts or item.entity_id not in self.conductors:
            return CreditFit.NONE
        if item.birth_year is None:
            return CreditFit.NONE
        first, last = item.birth_year + MIN_AGE, item.death_year
        if credits.concert_years:
            alive = all(first <= year and (last is None or year <= last) for year in credits.concert_years)
            return CreditFit.DATED if alive else CreditFit.NONE
        if last is not None and last < RECORDING_ERA:
            return CreditFit.NONE
        if any(year < first for year in credits.release_years):
            return CreditFit.NONE
        return CreditFit.PLAUSIBLE


def _conducts(role: str, discipline: str | None) -> bool:
    """Some sources file the conductor among the soloists, by discipline."""
    return CONDUCTOR in (role.lower(), (discipline or "").strip().lower())


def _year(value: str | None) -> int | None:
    return int(value) if value and len(value) == 4 and value.isdecimal() else None


def load_performing(session: Session) -> Performing:
    """Read every person's credits and Wikidata's conductors from silver."""
    credits: dict[uuid.UUID, Credits] = {}
    concert_year = func.substr(Concert.date, 1, 4)
    release_year = func.substr(Recording.release_date, 1, 4)
    concerts = (
        select(
            ConcertParticipant.entity_id,
            ConcertParticipant.role,
            ConcertParticipant.discipline,
            concert_year,
            func.count(),
        )
        .join(Concert, Concert.id == ConcertParticipant.concert_id)
        .group_by(
            ConcertParticipant.entity_id, ConcertParticipant.role, ConcertParticipant.discipline, concert_year
        )
    )
    recordings = (
        select(
            RecordingParticipant.entity_id,
            RecordingParticipant.role,
            RecordingParticipant.discipline,
            release_year,
            func.count(),
        )
        .join(Recording, Recording.id == RecordingParticipant.recording_id)
        .group_by(
            RecordingParticipant.entity_id,
            RecordingParticipant.role,
            RecordingParticipant.discipline,
            release_year,
        )
    )
    for statement, live in ((concerts, True), (recordings, False)):
        for entity_id, role, discipline, value, count in session.execute(statement):
            if entity_id is None or role == "ensemble":
                continue
            found = credits.setdefault(entity_id, Credits())
            year = _year(value)
            if conducted := _conducts(role, discipline):
                found.conducted += count
            else:
                found.other += count
            if year is None:
                continue
            if not live:
                found.release_years.add(year)
            elif conducted:
                found.concert_years.add(year)

    profession = aliased(Entity)
    conductors = session.scalars(
        select(Claim.subject_id)
        .join(profession, profession.id == Claim.object_id)
        .join(Source, Source.id == Claim.source_id)
        .where(
            Claim.predicate == "has_profession",
            profession.label == CONDUCTOR,
            Source.name == WIKIDATA_SOURCE,
        )
    )
    return Performing(credits=credits, conductors=frozenset(conductors))
