"""Find each person's surname from everything silver holds about the name.

Ingest splits a person's name the moment it mints the entity
(:func:`~composer_warehouse.ingestion.entities.get_or_create_entity`), from that
one label: at its comma when the source printed "Surname, Given", else at the
last word. The last word is only a guess, and the entity's other sources often
know better. This pass reads them, and keeps the most trusted split (see
:data:`~composer_models.person_names.PRECEDENCE`):

1. the label's own comma, which nothing overrides;
2. Wikidata's family names (P734) and given names (P735), from the wikidata
   record's ``family_names`` and ``given_names``: "Tan" makes Tan Dun's
   surname "Tan", where a library's "Dun, Tan" would make it "Dun"; see
   :func:`~composer_models.person_names.split_with_family_names`;
3. another record or work mention of the same entity printed surname-first:
   IMSLP's "Vaughan Williams, Ralph" splits the "Ralph Vaughan Williams" the
   entity is labelled, where the last word would make him "Williams";
4. a source's own name fields: pianist_genealogy's ``last_name``, the LA
   Phil's ``family_name``, Open Opus's short ``name`` ("Vaughan Williams");
5. the last-word guess;
6. for a single name ("Brahms", as programmes print him), the name itself, when
   some other person's name is split at that word by rule 1, 3 or 4 (not 2:
   Wikidata's family names include given names and mononyms, "Mary", "Pink").

A record under the same name key (the dedup key without its QID) is the same
name in another order or spelling, so where its comma falls is where the
label's surname starts. Its surname must still be how the label ends, word for
word (accents and case aside), or it is not used. Wikidata's family names
must likewise be words of the label: one transliterated differently
("Rakhmaninov" for "Rachmaninoff") is passed over for the other rules.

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
    PARTICLES,
    RECORD,
    SOURCE_FIELDS,
    NameParts,
    best,
    fold_surname,
    split_person_label,
    split_with_family_names,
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

type StatedNames = tuple[tuple[str, ...], tuple[str, ...]]
"""A person's family names and given names as Wikidata states them."""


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


def _labels(value: object) -> tuple[str, ...]:
    """The labels of a list of ``{"item", "label"}`` names, in its order."""
    if not isinstance(value, list):
        return ()
    found: list[str] = []
    for name in cast(list[object], value):
        text = cast(dict[object, object], name).get("label") if isinstance(name, dict) else None
        if isinstance(text, str) and text.strip():
            found.append(text.strip())
    return tuple(found)


def stated_names(raw: object) -> StatedNames | None:
    """The family and given names a wikidata record lists (``family_names``,
    ``given_names``), or ``None`` when it lists no family name."""
    if not isinstance(raw, dict):
        return None
    payload = cast(dict[object, object], raw)
    families = _labels(payload.get("family_names"))
    return (families, _labels(payload.get("given_names"))) if families else None


def _printed_surname(name: str) -> str | None:
    """The surname ``name`` states by printing it "Surname, Given"."""
    parts = split_person_label(clean_person_label(name))
    if parts.source != COMMA or parts.sort_name is None:
        return None
    return parts.sort_name.partition(",")[0]


@dataclass
class NameEvidence:
    """What silver says about where one name's surname is."""

    printed: Counter[str] = field(default_factory=Counter[str])
    """Surnames printed before a comma, by how many records printed them."""
    fields: Counter[str] = field(default_factory=Counter[str])
    """Surnames in a source's own fields."""
    stated: Counter[StatedNames] = field(default_factory=Counter[StatedNames])
    """Family and given names Wikidata states."""

    def update(self, other: NameEvidence) -> None:
        self.printed.update(other.printed)
        self.fields.update(other.fields)
        self.stated.update(other.stated)


def _evidence(session: Session) -> dict[uuid.UUID, NameEvidence]:
    """Everything silver says about where each person's surname is."""
    evidence: defaultdict[uuid.UUID, NameEvidence] = defaultdict(NameEvidence)
    person = select(Entity.id).where(Entity.kind == "person")
    names: list[tuple[uuid.UUID | None, str | None]] = []
    names += session.execute(
        select(EntityRecord.entity_id, EntityRecord.name).where(
            EntityRecord.entity_id.in_(person), EntityRecord.name.contains(",")
        )
    ).all()
    names += session.execute(
        select(RawWorkMention.composer_entity_id, RawWorkMention.raw_composer)
        .where(RawWorkMention.composer_entity_id.in_(person), RawWorkMention.raw_composer.contains(","))
        .distinct()
    ).all()
    for entity_id, name in names:
        if entity_id is not None and name and (surname := _printed_surname(name)):
            evidence[entity_id].printed[surname] += 1
    raws = session.execute(
        select(EntityRecord.entity_id, EntityRecord.raw).where(
            EntityRecord.entity_id.in_(person),
            EntityRecord.raw.contains('"family_name"')
            | EntityRecord.raw.contains('"last_name"')
            | EntityRecord.raw.contains('"complete_name"')
            | EntityRecord.raw.contains('"family_names"'),
        )
    )
    for entity_id, raw in raws:
        try:
            payload: object = json.loads(raw)
        except ValueError:
            continue
        if entity_id is None:
            continue
        if surname := surname_field(payload):
            evidence[entity_id].fields[surname] += 1
        if stated := stated_names(payload):
            evidence[entity_id].stated[stated] += 1
    return evidence


def _ranked(surnames: Counter[str]) -> list[str]:
    """The most often stated first, then the longer (more words told apart)."""
    return sorted(surnames, key=lambda s: (-surnames[s], -len(s.split()), s))


def _extends(longer: str, shorter: str) -> bool:
    """Whether surname ``longer`` is ``shorter`` with more words in front:
    "Maxwell Davies" of "Davies"."""
    long_words, short_words = fold_surname(longer).split(), fold_surname(shorter).split()
    return len(long_words) > len(short_words) and long_words[-len(short_words) :] == short_words


def _stated(surname: str, families: tuple[str, ...]) -> bool:
    """Whether every word of ``surname`` is a word of the stated ``families``
    (a particle aside)."""
    stated = set(fold_surname(" ".join(families)).split())
    return all(word in stated or word in PARTICLES for word in fold_surname(surname).split())


def choose_both(
    label: str, sort_name: str | None, name_source: str | None, evidence: NameEvidence | None = None
) -> tuple[NameParts, NameParts]:
    """The split a person labelled ``label`` gets, given the evidence, and the
    split it would get without Wikidata's names."""
    if name_source == COMMA and sort_name:
        own = split_person_label(sort_name)
        if own.source == COMMA:
            return own, own
    own = split_person_label(label)
    if own.source == COMMA:
        return own, own
    evidence = evidence or NameEvidence()
    candidates = [split_with_surname(own.label, s, RECORD) for s in _ranked(evidence.printed)]
    candidates += [split_with_surname(own.label, s, SOURCE_FIELDS) for s in _ranked(evidence.fields)]
    printed = best([c for c in candidates if c is not None] + [own]) or own
    stated = evidence.stated
    found = (
        (split_with_family_names(own.label, *names), names[0])
        for names in sorted(stated, key=lambda n: (-stated[n], n))
    )
    wikidata, families = next(((parts, f) for parts, f in found if parts is not None), (None, ()))
    if wikidata is None or wikidata.surname is None:
        return printed, printed
    if printed.source in (RECORD, SOURCE_FIELDS) and (
        # A source that marks more words as the surname than Wikidata states
        # ("Maxwell Davies, Peter" where Wikidata has "Davies", a Spanish
        # "Bernal Jiménez" with only "Jiménez" stated) is not contradicted,
        # only told more.
        _extends(printed.surname or "", wikidata.surname)
        # Nor is one Wikidata's split extends past what it states: "Zwilich,
        # Ellen Taaffe" where only the maiden name "Taaffe" is stated.
        or not _stated(wikidata.surname, families)
    ):
        return printed, printed
    return wikidata, printed


def choose(
    label: str, sort_name: str | None, name_source: str | None, evidence: NameEvidence | None = None
) -> NameParts:
    """The split a person labelled ``label`` gets, given the evidence."""
    return choose_both(label, sort_name, name_source, evidence)[0]


def _name_key(dedup_key: str) -> str:
    """The part of a person's key that is the name: the key without its QID."""
    return dedup_key.rsplit("|", 1)[0] if wikidata_id(dedup_key) else dedup_key


def _pooled(evidence: dict[uuid.UUID, NameEvidence], keys: dict[uuid.UUID, str]) -> dict[str, NameEvidence]:
    """``evidence`` summed over the persons sharing a name key: "Ralph Vaughan
    Williams" keyed with his QID and without it are one name, whichever of the
    two entities IMSLP's "Vaughan Williams, Ralph" landed on."""
    pooled: defaultdict[str, NameEvidence] = defaultdict(NameEvidence)
    for entity_id, found in evidence.items():
        if (key := keys.get(entity_id)) is not None:
            pooled[key].update(found)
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
    evidence = _pooled(_evidence(session), keys)

    both = {
        row.id: choose_both(row.label, row.sort_name, row.name_source, evidence.get(keys[row.id]))
        for row in rows
    }
    chosen = {entity_id: parts for entity_id, (parts, _) in both.items()}
    # A single name is a surname when somebody's name is split at it on a
    # source's word, not on the last-word guess. Not on Wikidata's: its family
    # names include given names and mononyms ("Mary", "Pink") that would make
    # every bare one a surname; a name Wikidata splits counts as it would
    # without it.
    surnames = frozenset(
        fold_surname(parts.surname)
        for _, parts in both.values()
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
