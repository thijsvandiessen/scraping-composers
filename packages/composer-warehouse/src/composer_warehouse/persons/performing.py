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

Credits also count against a pair (:meth:`Performing.rules_out`): a record most
of whose concerts lie outside an item's lifetime is not that item, however rare
the name.

The credits come from the derived concert and recording tables, so those have
to be derived first (:func:`composer_warehouse.credits.derive_credits`).
"""

from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from collections.abc import Collection
from dataclasses import dataclass, field
from enum import IntEnum
from functools import cache

from composer_models import (
    Claim,
    Concert,
    ConcertParticipant,
    Entity,
    RawWorkMention,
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


DEATH_SLACK = 5
"""Years after someone's death in which a concert is still put down to a wrong
date, of either."""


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
    named_concerts: Counter[int] = field(default_factory=Counter[int])
    """Dated concerts per year whose credit says what they did: conduct, or play
    or sing something."""
    bare_concerts: Counter[int] = field(default_factory=Counter[int])
    """Dated concerts per year whose credit doesn't. Some sources list a
    programme's composers that way."""
    named_recordings: int = 0
    """Recordings whose credit says what they did."""

    def perform(self, year: int | None, count: int, *, conducted: bool, named: bool) -> None:
        """Date ``count`` concerts."""
        if year is None:
            return
        (self.conducted_years if conducted else self.played_years).add(year)
        (self.named_concerts if named else self.bare_concerts)[year] += count

    def release(self, year: int | None, count: int, *, named: bool) -> None:
        """Date ``count`` recordings."""
        if named:
            self.named_recordings += count
        if year is not None:
            self.release_years.add(year)

    def add(self, other: Credits) -> None:
        """Count ``other``'s credits too."""
        self.conducted += other.conducted
        self.other += other.other
        self.named_recordings += other.named_recordings
        self.played.update(other.played)
        self.named_concerts.update(other.named_concerts)
        self.bare_concerts.update(other.bare_concerts)
        self.conducted_years |= other.conducted_years
        self.played_years |= other.played_years
        self.release_years |= other.release_years

    @property
    def mostly_conducts(self) -> bool:
        return self.conducted > self.other

    @property
    def instruments(self) -> frozenset[str]:
        """The instrument families they are known for (:data:`MAIN_SHARE`)."""
        total = self.played.total()
        return frozenset(family for family, count in self.played.items() if count >= MAIN_SHARE * total)


def is_a_namesakes(
    credits: Credits, birth_years: Collection[int], death_years: Collection[int], works: int
) -> bool:
    """Whether someone with these dates, and ``works`` works to their name, can't
    be the performer: most of the concerts lie outside their lifetime.

    Of the years sources disagree on, the ones that allow the most count. A
    credit that doesn't say what they did counts only for someone who composed
    nothing, since the composer is sometimes listed with the performers. A
    recording says less (see :data:`RECORDING_ERA`), so those count only without
    concerts, and against someone better known as a composer not at all.
    """
    first = min(birth_years) + MIN_AGE if birth_years else None
    last = max(death_years) if death_years else None
    concerts = credits.named_concerts if works else credits.named_concerts + credits.bare_concerts
    if concerts:
        outside = sum(
            count
            for year, count in concerts.items()
            if (first is not None and year < first) or (last is not None and year > last + DEATH_SLACK)
        )
        return outside * 2 > concerts.total()
    return last is not None and last < RECORDING_ERA and credits.named_recordings > works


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
    composers: frozenset[uuid.UUID] = frozenset()
    works: dict[uuid.UUID, int] = field(default_factory=dict[uuid.UUID, int])
    """How many work titles name each person as the composer."""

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

    def composes_too(self, record: PersonRecord, item: PersonRecord) -> bool:
        """Whether both are composers: ``record`` is known for its works rather
        than for performing, and Wikidata calls ``item`` a composer."""
        credits = self.credits.get(record.entity_id)
        performed = 0 if credits is None else credits.conducted + credits.other
        return item.entity_id in self.composers and self.works.get(record.entity_id, 0) > performed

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

    def rules_out(self, record: PersonRecord, item: PersonRecord, *, by_name: bool) -> bool:
        """Whether ``record``'s credits show it is someone else than ``item``:
        they lie outside its lifetime, or, for a pair with only the name in
        common (``by_name``), ``record`` plays an instrument and ``item`` only
        sings. The other way round says less: a "bass" may be either."""
        credits = self.credits.get(record.entity_id)
        if credits is None:
            return False
        if is_a_namesakes(credits, item.birth_years, item.death_years, self.works.get(record.entity_id, 0)):
            return True
        return (
            by_name
            and self.players.get(item.entity_id) == frozenset({VOICE})
            and not credits.mostly_conducts
            and bool(credits.instruments)
            and VOICE not in credits.instruments
        )


@cache
def families_in(credit: str) -> frozenset[str]:
    """The instrument families ``credit`` names, every voice read as one."""
    return frozenset(VOICE if name in _VOICES else family_of(name) for name in instruments_in(credit))


def _conducts(role: str, discipline: str | None) -> bool:
    """Some sources file the conductor among the soloists, by discipline."""
    return CONDUCTOR in (role.lower(), (discipline or "").strip().lower())


def _year(value: str | None) -> int | None:
    return int(value) if value and len(value) == 4 and value.isdecimal() else None


def load_credits(session: Session) -> dict[uuid.UUID, Credits]:
    """Everyone's concert and recording credits, ensembles left out."""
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
            conducted = _conducts(role, discipline)
            families = families_in(discipline or "")
            if conducted:
                found.conducted += count
            else:
                found.other += count
                found.played.update(dict.fromkeys(families, count))
            named = conducted or bool(families)
            if live:
                found.perform(_year(value), count, conducted=conducted, named=named)
            else:
                found.release(_year(value), count, named=named)
    return credits


def composed_mentions(session: Session) -> dict[uuid.UUID, int]:
    """How many work titles name each person as the composer. Read from the
    mentions, because folding works together moves the works between spellings."""
    rows = session.execute(
        select(RawWorkMention.composer_entity_id, func.count()).group_by(RawWorkMention.composer_entity_id)
    )
    return {entity_id: count for entity_id, count in rows if entity_id is not None}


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
        credits=load_credits(session),
        conductors=frozenset(professions[CONDUCTOR]),
        players={entity_id: frozenset(families) for entity_id, families in players.items()},
        only_perform=frozenset(fetched).difference(*professions.values()),
        composers=frozenset(professions["composer"]),
        works=composed_mentions(session),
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
