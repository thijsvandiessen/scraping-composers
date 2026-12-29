"""Who taught whom, from the ``student_of`` and ``teacher_of`` claims (#491).

A lesson is one link however it was stated: "A studied with B" and "B taught A",
from any number of sources, all prove the same teacher and pupil. The links are
walked a generation at a time, one query each, with every person met once: the
claims do contain circles, and a breadth-first walk both ends on them and finds
the shortest way. In silver a duplicate spelling's claims count for the person it
is linked to; gold has collapsed those already.
"""

import uuid
from collections.abc import Collection, Iterator
from dataclasses import dataclass, field
from itertools import batched, pairwise
from typing import Literal

from composer_models import Claim, Entity, EntityRecord, Source
from composer_schema import decode_qualifiers
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, aliased

from ..errors import NotFoundError
from ..schemas import (
    LineageOut,
    LineagePathOut,
    LineagePathPerson,
    LineagePerson,
    TeachingLink,
    TeachingStatement,
)
from .common import deep_link

#: Ids per ``IN`` list, under SQLite's and Postgres's caps on bound parameters.
_BATCH = 5_000

type _Pair = tuple[uuid.UUID, uuid.UUID]  # teacher, pupil
type _End = Literal["teacher", "pupil"]


@dataclass
class _Lessons:
    """The links read so far, and the names of the people on them."""

    names: dict[uuid.UUID, str] = field(default_factory=dict[uuid.UUID, str])
    links: dict[_Pair, list[TeachingStatement]] = field(default_factory=dict[_Pair, list[TeachingStatement]])

    def link(self, pair: _Pair) -> TeachingLink:
        teacher, pupil = pair
        statements = sorted(self.links[pair], key=lambda s: s.source)
        return TeachingLink(teacher_id=teacher, pupil_id=pupil, statements=statements)


def _read(db: Session, lessons: _Lessons, people: Collection[uuid.UUID], end: _End) -> set[_Pair]:
    """Every link on which one of *people* is the *end*, added to *lessons*."""
    found: set[_Pair] = set()
    # one claim can come up from both of its ends, so a pair read before is left alone
    known = set(lessons.links)
    subject, obj = aliased(Entity), aliased(Entity)
    # the claim's teacher and pupil, which side each is on depending on who said it
    for predicate, ends in (("student_of", (obj, subject)), ("teacher_of", (subject, obj))):
        teacher, pupil = ends
        side = Claim.object_id if (end == "teacher") == (teacher is obj) else Claim.subject_id
        for ids in batched(sorted(people, key=str), _BATCH):
            spellings = select(Entity.id).where(or_(Entity.id.in_(ids), Entity.canonical_entity_id.in_(ids)))
            rows = db.execute(
                select(
                    func.coalesce(teacher.canonical_entity_id, teacher.id),
                    func.coalesce(pupil.canonical_entity_id, pupil.id),
                    Claim.qualifiers,
                    Source.name,
                    Source.base_url,
                    EntityRecord.url,
                )
                .select_from(Claim)
                .join(subject, subject.id == Claim.subject_id)
                .join(obj, obj.id == Claim.object_id)
                .join(Source, Source.id == Claim.source_id)
                .outerjoin(EntityRecord, EntityRecord.id == Claim.record_id)
                .where(Claim.predicate == predicate, side.in_(spellings))
                .order_by(Claim.id)
            ).all()
            for teacher_id, pupil_id, qualifiers, source, base_url, url in rows:
                pair = (teacher_id, pupil_id)
                if teacher_id == pupil_id:
                    continue  # two spellings of one person, linked after the claim was made
                found.add(pair)
                if pair in known:
                    continue
                said = decode_qualifiers(qualifiers)
                statement = TeachingStatement(
                    source=source,
                    source_url=deep_link(url, base_url),
                    subject=said.get("subject"),
                    start=said.get("start"),
                    end=said.get("end"),
                    kind=said.get("kind"),
                )
                if statement not in (statements := lessons.links.setdefault(pair, [])):
                    statements.append(statement)
    _name(db, lessons, {person for pair in found for person in pair})
    return found


def _name(db: Session, lessons: _Lessons, people: Collection[uuid.UUID]) -> None:
    unnamed = [person for person in people if person not in lessons.names]
    for ids in batched(unnamed, _BATCH):
        lessons.names.update(
            (entity_id, label)
            for entity_id, label in db.execute(select(Entity.id, Entity.label).where(Entity.id.in_(ids)))
        )


def _person(db: Session, person_id: uuid.UUID) -> uuid.UUID:
    """The person *person_id* stands for: itself, or who it is a duplicate of."""
    entity = db.get(Entity, person_id)
    if entity is None or entity.kind != "person":
        raise NotFoundError("person not found")
    return entity.canonical_entity_id or entity.id


def _generations(
    db: Session, lessons: _Lessons, start: uuid.UUID, end: _End, depth: int
) -> Iterator[list[uuid.UUID]]:
    """The people *start* leads to by going from the *end* of a link to its
    other one: their teachers from the pupil's end, generation by generation.
    The best attested come first, then by name."""
    met, generation = {start}, {start}
    for _ in range(depth):
        pairs = _read(db, lessons, generation, end)
        sources: dict[uuid.UUID, set[str]] = {}
        for pair in pairs:
            other = pair[0] if end == "pupil" else pair[1]
            if other not in met:
                sources.setdefault(other, set()).update(s.source for s in lessons.links[pair])
        if not sources:
            return
        yield sorted(sources, key=lambda p: (-len(sources[p]), lessons.names[p], str(p)))
        generation = set(sources)
        met |= generation


def person_lineage(db: Session, person_id: uuid.UUID, up: int, down: int, limit: int) -> LineageOut:
    """The person's teachers, their teachers, ... for *up* generations, and their
    pupils for *down*, nearest first and at most *limit* people each way."""
    focus = _person(db, person_id)
    lessons = _Lessons()
    _name(db, lessons, [focus])
    generations: dict[uuid.UUID, int] = {focus: 0}
    truncated = False
    walks: tuple[tuple[_End, int, int], ...] = (("pupil", up, -1), ("teacher", down, 1))
    for end, depth, step in walks:
        room = limit
        for distance, people in enumerate(_generations(db, lessons, focus, end, depth), start=1):
            for person in people[:room]:
                generations.setdefault(person, step * distance)
            truncated |= len(people) > room
            room -= len(people)
            if room < 0:
                break
    people = [
        LineagePerson(id=person, label=lessons.names[person], generation=generation)
        for person, generation in generations.items()
    ]
    return LineageOut(
        person_id=focus,
        label=lessons.names[focus],
        people=people,
        links=[lessons.link(p) for p in lessons.links if p[0] in generations and p[1] in generations],
        truncated=truncated,
    )


def teaching_path(db: Session, start_id: uuid.UUID, goal_id: uuid.UUID, max_depth: int) -> LineagePathOut:
    """The fewest lessons that lead from one person to the other, going from
    pupil to teacher or back at each step; empty when *max_depth* is not enough.

    Searched from both ends at once, always growing the smaller side. Each side
    grows by whole steps, so the first person they share is on a shortest way.
    """
    start, goal = _person(db, start_id), _person(db, goal_id)
    lessons = _Lessons()
    _name(db, lessons, [start, goal])
    # who each side has met, and through whom
    met: tuple[dict[uuid.UUID, uuid.UUID | None], ...] = ({start: None}, {goal: None})
    edge = [{start}, {goal}]
    meeting = {start} & {goal}
    for _ in range(max_depth):
        if meeting or not edge[0] or not edge[1]:
            break
        side = 0 if len(edge[0]) <= len(edge[1]) else 1
        pairs = _read(db, lessons, edge[side], "teacher") | _read(db, lessons, edge[side], "pupil")
        reached: set[uuid.UUID] = set()
        # by name, so that of several shortest ways the same one always wins
        for teacher, pupil in sorted(pairs, key=lambda p: [(lessons.names[i], str(i)) for i in p]):
            for here, there in ((teacher, pupil), (pupil, teacher)):
                if here in edge[side] and there not in met[side]:
                    met[side][there] = here
                    reached.add(there)
        edge[side] = reached
        meeting = reached & met[1 - side].keys()
    if not meeting:
        return LineagePathOut(people=[], links=[])

    def back(side: int, person: uuid.UUID | None) -> list[uuid.UUID]:
        way: list[uuid.UUID] = []
        while person is not None:
            way.append(person)
            person = met[side][person]
        return way

    middle = min(meeting, key=lambda p: (lessons.names[p], str(p)))
    people = back(0, middle)[::-1] + back(1, middle)[1:]
    return LineagePathOut(
        people=[LineagePathPerson(id=p, label=lessons.names[p]) for p in people],
        links=[lessons.link(p) for a, b in pairwise(people) for p in ((a, b), (b, a)) if p in lessons.links],
    )
