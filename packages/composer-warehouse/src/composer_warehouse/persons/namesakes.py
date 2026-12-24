"""Credits that belong to a namesake of the person they were filed under.

An entity without a QID is keyed on its name, so two people of one name share it.
A concert archive's cellist "Joseph Schuster" lands on the composer Joseph
Schuster (1748-1812) that another source described, and once the composer is
linked to Wikidata he appears to have played 76 concerts from 1936 on.

The entity's own dates give it away: nobody performs before they are ten or
after they have died. When most of an entity's concerts are impossible that way
(:func:`~.performing.is_a_namesakes`), all its performance credits are moved to
an entity of their own, with the same name and nothing else known. That one is
then linked like any other performer (:mod:`.authority`), and never to the
person it was split from (:func:`namesake_pairs`).

A few impossible concerts among many are a misdated programme, not a second
person, so those stay where they are.
"""

from __future__ import annotations

import logging
import uuid

from composer_models import Claim, ConcertParticipant, Entity, RecordingParticipant
from composer_models.normalize import entity_uuid, wikidata_id
from sqlalchemy import select, update
from sqlalchemy.orm import Session, aliased

from .corpus import load_records
from .performing import Credits, composed_mentions, is_a_namesakes, load_credits

log = logging.getLogger(__name__)

NAMESAKE_SUFFIX = "|performer"
"""Ends the dedup key of an entity split off here. No label's key holds a ``|``,
so no name a source prints resolves to one."""


def _split_off(session: Session) -> dict[uuid.UUID, uuid.UUID]:
    """Every entity split off so far, mapped to the one it was split from."""
    keys = session.execute(
        select(Entity.id, Entity.dedup_key).where(
            Entity.kind == "person", Entity.dedup_key.endswith(NAMESAKE_SUFFIX, autoescape=True)
        )
    )
    return {entity_id: entity_uuid("person", key.removesuffix(NAMESAKE_SUFFIX)) for entity_id, key in keys}


def namesake_pairs(session: Session) -> list[tuple[uuid.UUID, uuid.UUID]]:
    """The entities split off and the ones they were split from: two people each."""
    return list(_split_off(session).items())


def _namesake_of(session: Session, entity: Entity) -> uuid.UUID:
    """The entity that takes ``entity``'s credits, created on first use."""
    key = entity.dedup_key + NAMESAKE_SUFFIX
    entity_id = entity_uuid("person", key)
    if session.get(Entity, entity_id) is None:
        session.add(
            Entity(
                id=entity_id,
                kind="person",
                dedup_key=key,
                label=entity.label,
                given_name=entity.given_name,
                surname=entity.surname,
                sort_name=entity.sort_name,
                name_source=entity.name_source,
            )
        )
        session.flush()
    return entity_id


def separate_namesakes(session: Session) -> int:
    """Give every impossible performer's credits to a namesake (see the module doc).

    Runs at the end of each derivation of concerts or recordings, which start
    over from the printed names. Returns how many entities were split.
    """
    split = _split_off(session)
    credits: dict[uuid.UUID, Credits] = {}
    for entity_id, found in load_credits(session).items():
        credits.setdefault(split.get(entity_id, entity_id), Credits()).add(found)

    dated = aliased(Claim)
    candidates = [
        entity
        for entity in session.scalars(
            select(Entity).where(
                Entity.kind == "person",
                Entity.id.in_(select(dated.subject_id).where(dated.predicate.in_(("born_on", "died_on")))),
            )
        )
        if entity.id in credits and wikidata_id(entity.dedup_key) is None
    ]
    by_id = {entity.id: entity for entity in candidates}
    works = composed_mentions(session)
    count = 0
    for record in load_records(session, candidates):
        entity = by_id[record.entity_id]
        if not is_a_namesakes(
            credits[entity.id], record.birth_years, record.death_years, works.get(entity.id, 0)
        ):
            continue
        namesake = _namesake_of(session, entity)
        for participant in (ConcertParticipant, RecordingParticipant):
            session.execute(
                update(participant)
                .where(participant.entity_id == entity.id, participant.role != "ensemble")
                .values(entity_id=namesake)
                .execution_options(synchronize_session=False)
            )
        log.debug("%s: credits moved to a namesake", entity.label)
        count += 1
    log.info("%d person(s) credited with someone else's performances, moved to a namesake", count)
    session.commit()
    return count
