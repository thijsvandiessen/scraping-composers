"""Find each person's surname from everything silver holds about the name.

Ingest splits a person's name the moment it mints the entity
(:func:`~composer_warehouse.ingestion.entities.get_or_create_entity`), from that
one label: at its comma when the source printed "Surname, Given", else at the
last word. The last word is only a guess, and the entity's other sources often
know better. This pass reads them, and keeps the most trusted split (see
:data:`~composer_models.person_names.PRECEDENCE`):

1. the label's own comma, which nothing overrides;
2. another record or work mention of the same entity printed surname-first:
   IMSLP's "Vaughan Williams, Ralph" splits the "Ralph Vaughan Williams" the
   entity is labelled, where the last word would make him "Williams";
3. a source's own name fields: pianist_genealogy's ``last_name``, the LA
   Phil's ``family_name``, Open Opus's short ``name`` ("Vaughan Williams");
4. the last-word guess;
5. for a single name ("Brahms", as programmes print him), the name itself, when
   some other person's name is split at that word by one of rules 1-3.

A record printed under the same name key (the dedup key without its QID) is
the same name in another order or spelling, so where its comma falls is where
the label's surname starts. Its surname must still be how the label ends, word
for word (accents and case aside), or it is not used.

The pass also splits any person minted before the name columns existed, so
it doubles as the backfill for a silver built earlier: such a person's
surname-first label is turned round here. Running it twice changes nothing.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import cast

from composer_models import Entity, EntityRecord, RawWorkMention
from composer_models.normalize import wikidata_id
from composer_models.person_names import (
    COMMA,
    HEURISTIC,
    RECORD,
    SOURCE_FIELDS,
    NameParts,
    best,
    fold_surname,
    split_person_label,
    split_with_surname,
    surname_alone,
)
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ..ingestion.entities import clean_person_label, person_name_columns

log = logging.getLogger(__name__)

#: Keys a source's raw record names the surname under. Open Opus's short
#: ``name`` ("Vaughan Williams", "Bach, J.C.") counts only beside its
#: ``complete_name``, where it is the name the composer is known by.
_SURNAME_KEYS = ("family_name", "last_name")


@dataclass
class PersonNameStats:
    persons: int = 0
    changed: int = 0
    by_source: Counter[str] = field(default_factory=Counter[str])
    """How many persons each rule split; ``unsplit`` for none."""


def surname_field(raw: object) -> str | None:
    """The surname a source's raw record states in a field of its own."""
    if not isinstance(raw, dict):
        return None
    payload = cast(dict[object, object], raw)
    for key in _SURNAME_KEYS:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    short, complete = payload.get("name"), payload.get("complete_name")
    if isinstance(short, str) and isinstance(complete, str) and short.strip() != complete.strip():
        return short.partition(",")[0].strip() or None
    return None


def _printed_surname(name: str) -> str | None:
    """The surname ``name`` states by printing it "Surname, Given"."""
    parts = split_person_label(clean_person_label(name))
    if parts.source != COMMA or parts.sort_name is None:
        return None
    return parts.sort_name.partition(",")[0]


def _evidence(session: Session) -> tuple[dict[uuid.UUID, Counter[str]], dict[uuid.UUID, Counter[str]]]:
    """(surnames printed before a comma, surnames in a source's fields), per person."""
    printed: dict[uuid.UUID, Counter[str]] = defaultdict(Counter)
    fields: dict[uuid.UUID, Counter[str]] = defaultdict(Counter)
    person = select(Entity.id).where(Entity.kind == "person")
    names: list[tuple[uuid.UUID | None, str | None]] = []
    names += session.execute(
        select(EntityRecord.entity_id, EntityRecord.name).where(
            EntityRecord.entity_id.in_(person), EntityRecord.name.contains(",")
        )
    ).tuples()
    names += session.execute(
        select(RawWorkMention.composer_entity_id, RawWorkMention.raw_composer)
        .where(RawWorkMention.composer_entity_id.in_(person), RawWorkMention.raw_composer.contains(","))
        .distinct()
    ).tuples()
    for entity_id, name in names:
        if entity_id is not None and name and (surname := _printed_surname(name)):
            printed[entity_id][surname] += 1
    raws = session.execute(
        select(EntityRecord.entity_id, EntityRecord.raw).where(
            EntityRecord.entity_id.in_(person),
            EntityRecord.raw.contains('"family_name"')
            | EntityRecord.raw.contains('"last_name"')
            | EntityRecord.raw.contains('"complete_name"'),
        )
    )
    for entity_id, raw in raws:
        try:
            payload: object = json.loads(raw)
        except ValueError:
            continue
        if entity_id is not None and (surname := surname_field(payload)):
            fields[entity_id][surname] += 1
    return printed, fields


def _ranked(surnames: Counter[str]) -> list[str]:
    """The most often stated first, then the longer (more words told apart)."""
    return sorted(surnames, key=lambda s: (-surnames[s], -len(s.split()), s))


def choose(
    label: str,
    sort_name: str | None,
    name_source: str | None,
    printed: Counter[str] | None = None,
    fields: Counter[str] | None = None,
) -> NameParts:
    """The split a person labelled ``label`` gets, given the evidence."""
    if name_source == COMMA and sort_name:
        own = split_person_label(sort_name)
        if own.source == COMMA:
            return own
    own = split_person_label(label)
    if own.source == COMMA:
        return own
    candidates = [split_with_surname(own.label, s, RECORD) for s in _ranked(printed or Counter())]
    candidates += [split_with_surname(own.label, s, SOURCE_FIELDS) for s in _ranked(fields or Counter())]
    return best([c for c in candidates if c is not None] + [own]) or own


def _name_key(dedup_key: str) -> str:
    """The part of a person's key that is the name: the key without its QID."""
    return dedup_key.rsplit("|", 1)[0] if wikidata_id(dedup_key) else dedup_key


def _pooled(evidence: dict[uuid.UUID, Counter[str]], keys: dict[uuid.UUID, str]) -> dict[str, Counter[str]]:
    """``evidence`` summed over the persons sharing a name key: "Ralph Vaughan
    Williams" keyed with his QID and without it are one name, whichever of the
    two entities IMSLP's "Vaughan Williams, Ralph" landed on."""
    pooled: dict[str, Counter[str]] = defaultdict(Counter)
    for entity_id, surnames in evidence.items():
        if (key := keys.get(entity_id)) is not None:
            pooled[key].update(surnames)
    return pooled


def refresh_person_names(session: Session) -> PersonNameStats:
    """Give every person the best split its evidence allows (see the module doc)."""
    rows = session.execute(
        select(
            Entity.id,
            Entity.dedup_key,
            Entity.label,
            Entity.given_name,
            Entity.surname,
            Entity.sort_name,
            Entity.name_source,
        ).where(Entity.kind == "person")
    ).all()
    keys = {row.id: _name_key(row.dedup_key) for row in rows}
    printed, fields = (_pooled(found, keys) for found in _evidence(session))

    chosen = {
        row.id: choose(
            row.label, row.sort_name, row.name_source, printed.get(keys[row.id]), fields.get(keys[row.id])
        )
        for row in rows
    }
    # A single name is a surname when somebody's name is split at it on the
    # source's word, not on the last-word guess.
    surnames = frozenset(
        fold_surname(parts.surname)
        for parts in chosen.values()
        if parts.surname and parts.source in (COMMA, RECORD, SOURCE_FIELDS)
    )
    stats = PersonNameStats()
    changes: list[dict[str, object]] = []
    for row in rows:
        parts = chosen[row.id]
        if parts.source in (None, HEURISTIC):
            parts = surname_alone(parts.label, surnames) or parts
        stats.persons += 1
        stats.by_source[parts.source if parts.split and parts.source else "unsplit"] += 1
        columns = person_name_columns(parts)
        current = {
            "label": row.label,
            "given_name": row.given_name,
            "surname": row.surname,
            "sort_name": row.sort_name,
            "name_source": row.name_source,
        }
        if columns != current:
            changes.append({"id": row.id, **columns})
    for batch in range(0, len(changes), 5000):
        session.execute(update(Entity), changes[batch : batch + 5000])
    stats.changed = len(changes)
    session.commit()
    log.info("person names: %d persons, %d changed, %s", stats.persons, stats.changed, dict(stats.by_source))
    return stats
