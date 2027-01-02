"""Shared teachers and pupils as evidence that a record is a Wikidata item (#518).

Wikidata names many people only as someone's teacher or pupil: an item with a
label and nothing else, since the sources fetch the lives of composers and
conductors. Such an item has no dates, profession or instrument to compare, so
the pair with "Arthur Newstead" from a genealogy stays under the auto threshold
for good. But both taught Katherine Bacon.

Two people of one name are rarely that close. Of the record and item pairs with
exactly the same name whose dates can be compared, 3.9% are more than ten years
apart; of those that also share a teacher or pupil, 0.5% (12 of 2,593, December
2026), most of them one person a source misdates.

So a record is linked to the item of exactly its name when both have a teacher,
or both a pupil, in common, unless anything known about the two contradicts
(:func:`~.catalogues.compatible`) or a second item of the name fits as well. The
teachers are compared as clusters, so this runs after the scored links.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable, Sequence

from composer_models import Claim
from sqlalchemy import select
from sqlalchemy.orm import Session

from .catalogues import Clusters, compatible
from .cluster import Edge
from .corpus import PersonRecord

METHOD = "shared_teacher"

#: The score of such a link, as a shared catalogue number's (:data:`.catalogues.SCORE`).
SCORE = 0.995

TEACHER = "teacher"
PUPIL = "pupil"

Relations = dict[uuid.UUID, set[tuple[str, uuid.UUID]]]
"""Each person's teachers and pupils, as ``(role, person)``."""


def teaching_relations(session: Session) -> Relations:
    """Who taught whom, read both ways round from ``student_of`` and ``teacher_of``."""
    relations: Relations = defaultdict(set)
    rows = session.execute(
        select(Claim.subject_id, Claim.predicate, Claim.object_id).where(
            Claim.predicate.in_(("student_of", "teacher_of")), Claim.object_id.is_not(None)
        )
    )
    for subject_id, predicate, object_id in rows:
        if object_id is None:
            continue
        pupil, teacher = (subject_id, object_id) if predicate == "student_of" else (object_id, subject_id)
        relations[pupil].add((TEACHER, teacher))
        relations[teacher].add((PUPIL, pupil))
    return dict(relations)


def teacher_links(
    records: Sequence[PersonRecord],
    relations: Relations,
    links: Iterable[Edge] = (),
    cannot_link: Iterable[tuple[uuid.UUID, uuid.UUID]] = (),
) -> list[tuple[PersonRecord, PersonRecord, int]]:
    """``(record, item, how many they share)`` for every record without a QID that
    shares a teacher or pupil with the one item of its name.

    ``links`` and ``cannot_link`` are the partition so far."""
    barred = list(cannot_link)
    clusters = Clusters(records, links, barred)
    apart = {frozenset((clusters.of(a), clusters.of(b))) for a, b in barred}
    items: dict[tuple[str, tuple[str, ...]], list[PersonRecord]] = defaultdict(list)
    for record in records:
        if record.wikidata_ids and record.entity_id in relations:
            items[(record.name.surname, record.name.given)].append(record)

    def related(entity_id: uuid.UUID) -> set[tuple[str, uuid.UUID]]:
        return {(role, clusters.of(other)) for role, other in relations[entity_id]}

    found: list[tuple[PersonRecord, PersonRecord, int]] = []
    for record in records:
        if record.wikidata_ids or not record.name.given or record.entity_id not in relations:
            continue
        ours, root = related(record.entity_id), clusters.of(record.entity_id)
        fitting: dict[str, tuple[PersonRecord, int]] = {}
        for item in items.get((record.name.surname, record.name.given), ()):
            shared = len(ours & related(item.entity_id))
            other = clusters.of(item.entity_id)
            if (
                shared
                and frozenset((root, other)) not in apart
                and (root == other or compatible(clusters.members[root], clusters.members[other]))
            ):
                (qid,) = item.wikidata_ids
                fitting[qid] = (item, shared)
        if len(fitting) == 1:
            ((item, shared),) = fitting.values()
            found.append((record, item, shared))
    return found
