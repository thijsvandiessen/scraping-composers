"""The gold quality check: how much of what readers see is still wrong.

Every ``promote`` counts the same defects in the gold it has just built, so
that a rebuild that makes something worse shows it at once: people and works
with more than one page, performances linked to no work, credits that lead to
no person or to one without a Wikidata id or a birth date.

The counts are part of :class:`~composer_gold.promote.PromoteStats`, so they
land in the build manifest and in the pipeline history. :func:`measure` takes
them from any gold, which is how the CLI gets the ones of the gold being
replaced; :func:`compare` puts two side by side.

The silver checks (:mod:`composer_warehouse.quality`) are the other half: they
find bad records as they come in, these find what is left of them on the pages.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass

from composer_models import (
    Claim,
    ConcertParticipant,
    ConcertWork,
    Entity,
    RawWorkMention,
    RecordingParticipant,
    RecordingWork,
    Work,
)
from composer_models.normalize import wikidata_id
from sqlalchemy import Connection, func, select

#: How much a share may grow, relative to itself, before it counts as worse:
#: new data moves every share a little.
TOLERANCE = 0.01


@dataclass(frozen=True)
class GoldQuality:
    """Defects in one gold database, each next to the total it is a part of.

    A credit is one person's part (conductor, soloist) in one concert or
    recording; ensembles are left out. A performance is one work on the
    programme of one concert or recording.
    """

    person_pages: int = 0
    person_pages_sharing_a_name: int = 0
    person_pages_without_birth_date: int = 0
    work_pages: int = 0
    work_pages_sharing_a_title: int = 0
    performances: int = 0
    performances_without_work: int = 0
    credits: int = 0
    credits_without_page: int = 0
    credits_without_wikidata: int = 0
    credits_without_birth_date: int = 0


#: (what it says, the defect's field, the total's field)
_CHECKS = (
    ("people sharing a name with another page", "person_pages_sharing_a_name", "person_pages"),
    ("people without a birth date", "person_pages_without_birth_date", "person_pages"),
    ("works sharing composer and title", "work_pages_sharing_a_title", "work_pages"),
    ("performances linked to no work", "performances_without_work", "performances"),
    ("credits linked to no person", "credits_without_page", "credits"),
    ("credits on people without a Wikidata id", "credits_without_wikidata", "credits"),
    ("credits on people without a birth date", "credits_without_birth_date", "credits"),
)


@dataclass(frozen=True)
class Comparison:
    """One check, now and in the gold before it (None when there was none)."""

    description: str
    count: int
    total: int
    count_before: int | None = None
    total_before: int | None = None

    @property
    def worse(self) -> bool:
        """Whether the defect's *share* grew: twice the concerts with twice the
        gaps is not worse data."""
        if self.count_before is None or not self.total_before or not self.total:
            return False
        return self.count / self.total > self.count_before / self.total_before * (1 + TOLERANCE)


def compare(now: GoldQuality, before: GoldQuality | None) -> list[Comparison]:
    return [
        Comparison(
            description,
            getattr(now, defect),
            getattr(now, total),
            getattr(before, defect) if before is not None else None,
            getattr(before, total) if before is not None else None,
        )
        for description, defect, total in _CHECKS
    ]


def _sharing(keys: Iterable[object]) -> int:
    """How many items have a key that another item has too."""
    return sum(count for count in Counter(keys).values() if count > 1)


def _performances(gold: Connection) -> tuple[int, int]:
    """Every (performance, without a work)."""
    total = without = 0
    for link in (ConcertWork, RecordingWork):
        count, linked = gold.execute(
            select(func.count(), func.count(RawWorkMention.work_id))
            .select_from(link)
            .join(RawWorkMention, RawWorkMention.id == link.mention_id)
        ).one()
        total += count
        without += count - linked
    return total, without


def measure(gold: Connection) -> GoldQuality:
    """Count every defect in the gold ``gold`` is connected to."""
    # The key is the name in natural order without case, accents or
    # punctuation, then the QID for a person who has one: two pages for
    # "Dvořák, Antonín" and "Antonin Dvorak" have the same name part.
    people = {
        row.id: row.dedup_key
        for row in gold.execute(select(Entity.id, Entity.dedup_key).where(Entity.kind == "person"))
    }
    dated = set(gold.scalars(select(Claim.subject_id).where(Claim.predicate == "born_on").distinct()))
    works = gold.execute(select(Work.composer_entity_id, Work.title_key)).all()
    performances, without_work = _performances(gold)

    credits: Counter[object] = Counter()
    for participant in (ConcertParticipant, RecordingParticipant):
        for entity_id, count in gold.execute(
            select(participant.entity_id, func.count())
            .where(participant.role != "ensemble")
            .group_by(participant.entity_id)
        ):
            credits[entity_id] += count
    on_people = {entity_id: count for entity_id, count in credits.items() if entity_id in people}

    return GoldQuality(
        person_pages=len(people),
        person_pages_sharing_a_name=_sharing(key.partition("|")[0] for key in people.values()),
        person_pages_without_birth_date=len(people.keys() - dated),
        work_pages=len(works),
        work_pages_sharing_a_title=_sharing(
            (composer, title) for composer, title in works if composer is not None
        ),
        performances=performances,
        performances_without_work=without_work,
        credits=credits.total(),
        credits_without_page=credits[None],
        credits_without_wikidata=sum(
            count for entity_id, count in on_people.items() if wikidata_id(people[entity_id]) is None
        ),
        credits_without_birth_date=sum(
            count for entity_id, count in on_people.items() if entity_id not in dated
        ),
    )
