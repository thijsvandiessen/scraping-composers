"""What a person performed, as evidence for which Wikidata musician they are.

A concert or recording source credits "Claudio Abbado, conductor" and nothing
else: no dates, no id. The model then has only the name to go on, and leaves
the pair with Wikidata's Claudio Abbado just under the auto threshold (0.961).
But the credits do say two things the name doesn't: what this person does, and
when. An item that does the same, alive at every one of those concerts, is a
much better match than the name alone (:class:`CreditFit`).

What someone does is one of two things. A person credited mostly as a conductor
fits an item Wikidata calls a conductor. Anyone else fits an item that plays or
sings one of the things they are mostly credited with, compared as families
(:func:`~composer_schema.instruments.family_of`), so a cor anglais credit fits an
oboist. Every voice is one family: sources and Wikidata often disagree on whether
someone is a baritone or a bass, and Wikidata's "opera singer" says neither.

The name with the wrong instrument says nothing. ``wikidata`` holds composers and
conductors only, so before ``wikidata_performers`` a tenor's name could only hit a
composer who happened to share it: about one in ten of the soloists whose concerts
could be checked had played outside that item's lifetime ("Carlo Bergonzi",
tenor, against the luthier who died in 1747). With the instrument agreeing it is
under one in a hundred, and those are mostly a misdated concert.

The credits come from the derived concert and recording tables, so those have
to be derived first (:func:`composer_warehouse.credits.derive_credits`).
"""

from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from enum import IntEnum
from functools import cache

from composer_models import (
    Claim,
    Concert,
    ConcertParticipant,
    Entity,
    Recording,
    RecordingParticipant,
    Source,
)
from composer_models.normalize import wikidata_id
from composer_schema.instruments import family_of, instruments_in
from sqlalchemy import func, select
from sqlalchemy.orm import Session, aliased

from .corpus import PersonRecord

CONDUCTOR = "conductor"
PLAYER = "player"
PERFORMERS_SOURCE = "wikidata_performers"
WIKIDATA_SOURCES = ("wikidata", PERFORMERS_SOURCE)

VOICE = "voice"
_VOICES = frozenset(
    {
        VOICE,
        "soprano",
        "mezzo-soprano",
        "alto",
        "contralto",
        "countertenor",
        "haute-contre",
        "tenor",
        "baritone",
        "bass-baritone",
        "bass",
    }
)

MIN_AGE = 10
"""Nobody conducts, plays or sings professionally younger than this. Lorin
Maazel led the New York Philharmonic at twelve. A prodigy younger still is left
to the model."""

MAIN_SHARE = 0.25
"""An instrument with at least this share of someone's credits is one they are
known for. Below it is a one-off, or a source's slip."""

RECORDING_ERA = 1900
"""Someone who died before this made no recordings."""


class CreditFit(IntEnum):
    """How well a person's credits fit an item."""

    NONE = 0
    """The item does something else, or a credit falls outside its lifetime."""

    PLAUSIBLE = 1
    """Does the same and could have performed all of it, but nothing shows they
    were alive for it: the record is credited with recordings only, whose release
    date says little since reissues follow for decades, or the item has no birth
    year."""

    DATED = 2
    """Does the same, and was alive, and at least :data:`MIN_AGE`, at every concert."""


@dataclass
class Credits:
    """One person's concert and recording credits, ensembles left out."""

    conducted: int = 0
    other: int = 0
    played: Counter[str] = field(default_factory=Counter[str])
    """How often they were credited with each instrument family."""
    conducted_years: set[int] = field(default_factory=set[int])
    """The years of the concerts they conducted."""
    played_years: set[int] = field(default_factory=set[int])
    """The years of the concerts they played or sang in."""
    release_years: set[int] = field(default_factory=set[int])

    @property
    def mostly_conducts(self) -> bool:
        return self.conducted > self.other

    @property
    def instruments(self) -> frozenset[str]:
        """The instrument families they are known for (:data:`MAIN_SHARE`)."""
        total = self.played.total()
        return frozenset(family for family, count in self.played.items() if count >= MAIN_SHARE * total)


@dataclass(frozen=True)
class Performing:
    """Who performed what, and what Wikidata says its musicians do."""

    credits: dict[uuid.UUID, Credits] = field(default_factory=dict[uuid.UUID, Credits])
    conductors: frozenset[uuid.UUID] = frozenset()
    players: dict[uuid.UUID, frozenset[str]] = field(default_factory=dict[uuid.UUID, frozenset[str]])
    """The instrument families of each item that plays or sings."""
    only_perform: frozenset[uuid.UUID] = frozenset()
    """The items ``wikidata_performers`` brought in that Wikidata calls neither a
    composer nor a conductor."""

    def role(self, record: PersonRecord) -> str | None:
        """What ``record`` is judged on: as a conductor, a player, or nothing."""
        credits = self.credits.get(record.entity_id)
        if credits is None:
            return None
        return CONDUCTOR if credits.mostly_conducts else PLAYER

    def does_the_same(self, record: PersonRecord, item: PersonRecord) -> bool:
        """Whether ``item`` does what ``record`` is mostly credited with."""
        credits = self.credits.get(record.entity_id)
        if credits is None:
            return False
        if credits.mostly_conducts:
            return item.entity_id in self.conductors
        return not credits.instruments.isdisjoint(self.players.get(item.entity_id, ()))

    def fit(self, record: PersonRecord, item: PersonRecord) -> CreditFit:
        """How ``record``'s credits fit ``item``, an entity with a QID."""
        credits = self.credits.get(record.entity_id)
        if credits is None or not self.does_the_same(record, item):
            return CreditFit.NONE
        first = None if item.birth_year is None else item.birth_year + MIN_AGE
        last = item.death_year
        years = credits.conducted_years if credits.mostly_conducts else credits.played_years
        if any((first and year < first) or (last and year > last) for year in years):
            return CreditFit.NONE
        if years and first is not None:
            return CreditFit.DATED
        if not years and last is not None and last < RECORDING_ERA:
            return CreditFit.NONE
        if first is not None and any(year < first for year in credits.release_years):
            return CreditFit.NONE
        return CreditFit.PLAUSIBLE


@cache
def families_in(credit: str) -> frozenset[str]:
    """The instrument families ``credit`` names, every voice read as one."""
    return frozenset(VOICE if name in _VOICES else family_of(name) for name in instruments_in(credit))


def _conducts(role: str, discipline: str | None) -> bool:
    """Some sources file the conductor among the soloists, by discipline."""
    return CONDUCTOR in (role.lower(), (discipline or "").strip().lower())


def _year(value: str | None) -> int | None:
    return int(value) if value and len(value) == 4 and value.isdecimal() else None


def _load_credits(session: Session) -> dict[uuid.UUID, Credits]:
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
                found.played.update(dict.fromkeys(families_in(discipline or ""), count))
            if year is None:
                continue
            if not live:
                found.release_years.add(year)
            else:
                (found.conducted_years if conducted else found.played_years).add(year)
    return credits


def load_performing(session: Session) -> Performing:
    """Read every person's credits and Wikidata's musicians from silver."""
    profession = aliased(Entity)
    professions: dict[str, set[uuid.UUID]] = defaultdict(set)
    for entity_id, label in session.execute(
        select(Claim.subject_id, profession.label)
        .join(profession, profession.id == Claim.object_id)
        .join(Source, Source.id == Claim.source_id)
        .where(Claim.predicate == "has_profession", Source.name.in_(WIKIDATA_SOURCES))
    ):
        professions[label].add(entity_id)
    fetched = session.scalars(
        select(Claim.subject_id)
        .join(Source, Source.id == Claim.source_id)
        .where(Source.name == PERFORMERS_SOURCE)
        .distinct()
    )
    players: dict[uuid.UUID, set[str]] = defaultdict(set)
    for entity_id, value in session.execute(
        select(Claim.subject_id, Claim.value)
        .join(Source, Source.id == Claim.source_id)
        .where(Claim.predicate == "performs_as", Source.name.in_(WIKIDATA_SOURCES))
    ):
        players[entity_id].update(families_in(value or ""))
    return Performing(
        credits=_load_credits(session),
        conductors=frozenset(professions[CONDUCTOR]),
        players={entity_id: frozenset(families) for entity_id, families in players.items()},
        only_perform=frozenset(fetched).difference(*professions.values()),
    )


def performer_names(session: Session) -> list[str]:
    """The names to ask Wikidata about: everyone credited with a concert or
    recording under a name alone, sorted.

    People already linked to an item are listed too. The list is what
    ``wikidata_performers`` fetches, so leaving out whoever its last run
    resolved would drop them from the next. A single word is left out: it names
    nobody in particular.
    """
    names: set[str] = set()
    for participant in (ConcertParticipant, RecordingParticipant):
        rows = session.execute(
            select(Entity.label, Entity.dedup_key)
            .join(participant, participant.entity_id == Entity.id)
            .where(Entity.kind == "person", participant.role != "ensemble")
            .distinct()
        )
        names.update(label for label, key in rows if wikidata_id(key) is None and len(label.split()) > 1)
    return sorted(names)
