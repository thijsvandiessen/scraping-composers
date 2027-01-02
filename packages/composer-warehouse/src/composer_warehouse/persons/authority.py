"""Anchor person identity on Wikidata rather than on pairwise name matching (#205).

Every Wikidata person entity is keyed on its QID, so it never fuses with
anything at ingest and is a stable identity that already knows the person's
other spellings: its ``also_known_as`` aliases are the variant-spelling
dictionary the pairwise matcher otherwise has to reconstruct from scratch.

So before the surname-blocked pairwise pass, every person entity *without* a
QID is looked up in an index of the QID entities' names: the primary label and
every alias, each under its alternate readings (#201). A record whose names hit
exactly one QID becomes a candidate pair with that item's entity, which the
dedupe pass scores with the ordinary model and links on the ordinary
threshold. This is a candidate generator, not a bypass of the model.

A record whose names hit several QIDs first drops the items its own dates rule
out: a birth or death year more than a decade from every one the item carries
is a different lifetime (:attr:`~.compare.YearLevel.CONFLICT`), so "Alexander
Varlamov, born 1904" is not the item born in 1801. If exactly one item is left
the record is anchored to it like any other; if none is, it names no item.

A record still naming several QIDs is the "John Williams" case: every one of
them fits it equally well, and picking one would be a coin flip. It is
recorded as ambiguous, with the candidate QIDs, and the dedupe pass holds back
every machine link it has, so it stays unlinked until a human decides. Dates
only narrow the candidates on a conflict, never on a near miss: the composer
(1932) and the guitarist (1941) are nine years apart, within what sources
disagree on for one man, so a record born in 1932 still names both.

Agreement on *both* years is stronger than a near miss is weak: if a trusted
source gives the record exactly the birth and death year of one item, and of
no other, it is that item (:func:`dates_confirm`). Otherwise an empty item that
happens to share the name ("Johann Sebastian Bach", Q638391, no dates) would
hold back the Bach born in 1685 and dead in 1750 that every source agrees on.

What a record performed settles a shared name too (:mod:`.performing`): of two
items named "Colin Davis", the only one Wikidata calls a conductor, alive at
every concert the record conducted, is the one. A trumpeter's credits pick the
only trumpeter in the same way.

The lookup is exact equality on the parsed surname and given names, which keeps
it conservative: word order and particles don't matter ("Beethoven, Ludwig van"
is "Ludwig van Beethoven"), but initials, nicknames and misspellings are left
for the model to weigh pairwise. A bare surname is never looked up: "Mozart"
is an alias of more than one Mozart, and a name with no given names cannot
tell namesakes apart anyway (#202).
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field

from .compare import YearLevel, respelled, year_level
from .corpus import PersonRecord
from .match import profile_readings
from .performing import CreditFit, Performing

METHOD = "authority"
"""Prefix of a :class:`~composer_models.PersonMatch` method the anchor pass decided."""

NameKey = tuple[str, tuple[str, ...]]
"""Surname and given names, in order: what the authority index is keyed on."""


def name_keys(record: PersonRecord) -> frozenset[NameKey]:
    """Every key ``record`` is filed or looked up under.

    The record's names under every reading the scorer compares them under
    (:func:`~.match.profile_readings`), so "Xiaogang Ye" read surname-first
    finds an item labelled "Ye Xiaogang". A reading without given names gives
    no key.
    """
    return frozenset(
        (reading.surname, reading.given)
        for reading in profile_readings(record.profile())
        if reading.surname and reading.given
    )


def _respelled_key(key: NameKey) -> NameKey:
    surname, given = key
    return surname, tuple(respelled(name) for name in given)


@dataclass(frozen=True)
class AuthorityIndex:
    """The QID entities, findable by any of their names."""

    qids: dict[NameKey, frozenset[str]]
    """The QIDs filed under each name key."""
    respelled: dict[NameKey, frozenset[str]]
    """The QIDs filed under each name key, with the given names :func:`~.compare.respelled`."""
    entities: dict[str, tuple[PersonRecord, ...]]
    """The entities carrying each QID: usually one, more when Wikidata's label
    changed between runs and the item was keyed under both."""

    @classmethod
    def build(cls, records: Sequence[PersonRecord]) -> AuthorityIndex:
        qids: dict[NameKey, set[str]] = defaultdict(set)
        spellings: dict[NameKey, set[str]] = defaultdict(set)
        entities: dict[str, list[PersonRecord]] = defaultdict(list)
        for record in records:
            for qid in record.wikidata_ids:
                entities[qid].append(record)
                for key in name_keys(record):
                    qids[key].add(qid)
                    spellings[_respelled_key(key)].add(qid)
        return cls(
            qids={key: frozenset(found) for key, found in qids.items()},
            respelled={key: frozenset(found) for key, found in spellings.items()},
            entities={qid: tuple(found) for qid, found in entities.items()},
        )

    def lookup(self, record: PersonRecord) -> frozenset[str]:
        """Every QID one of ``record``'s names is filed under."""
        found: set[str] = set()
        for key in name_keys(record):
            found.update(self.qids.get(key, ()))
        return frozenset(found)

    def lookup_respelled(self, record: PersonRecord) -> frozenset[str]:
        """Every QID filed under another spelling of ``record``'s given names."""
        found: set[str] = set()
        for key in name_keys(record):
            found.update(self.respelled.get(_respelled_key(key), ()))
        return frozenset(found)


def _years_conflict(ours: frozenset[int], theirs: frozenset[int]) -> bool:
    """Whether every pairing of two non-empty year sets is a different lifetime."""
    return bool(ours and theirs) and all(year_level(a, b) is YearLevel.CONFLICT for a in ours for b in theirs)


def dates_rule_out(record: PersonRecord, item: PersonRecord) -> bool:
    """Whether ``record``'s birth or death years put it in another lifetime than ``item``."""
    return _years_conflict(record.birth_years, item.birth_years) or _years_conflict(
        record.death_years, item.death_years
    )


def dates_confirm(record: PersonRecord, item: PersonRecord) -> bool:
    """Whether ``record`` lived exactly ``item``'s years, birth and death.

    A record dated only by low-trust sources (``birth_sources`` or
    ``death_sources`` empty) confirms nothing. One shared year is not enough:
    two namesakes born in the same year are common, sharing both is not.
    """
    return (
        bool(record.birth_sources and record.death_sources)
        and year_level(record.birth_year, item.birth_year) is YearLevel.EXACT
        and year_level(record.death_year, item.death_year) is YearLevel.EXACT
    )


def id_confirms(record: PersonRecord, item: PersonRecord) -> bool:
    """Whether the two carry the same MusicBrainz id, and no dates against it."""
    return bool(record.musicbrainz_ids & item.musicbrainz_ids) and not dates_rule_out(record, item)


def birth_confirms(record: PersonRecord, item: PersonRecord) -> bool:
    """Whether every source that dates ``record`` gives ``item``'s birth year,
    and nothing is known of a different year of death."""
    return (
        bool(record.birth_sources)
        and record.birth_years == frozenset({item.birth_year})
        and year_level(record.death_year, item.death_year) in (YearLevel.ABSENT, YearLevel.EXACT)
    )


def _fitting(
    record: PersonRecord, named: frozenset[str], index: AuthorityIndex
) -> tuple[frozenset[str], bool]:
    """The items of ``named`` that ``record``'s dates leave, and whether they
    confirm one: the item whose birth and death years it shares, if there is
    exactly one, or else every item the dates don't rule out."""
    left = frozenset(
        qid for qid in named if not all(dates_rule_out(record, item) for item in index.entities[qid])
    )
    confirmed = frozenset(
        qid for qid in left if any(dates_confirm(record, item) for item in index.entities[qid])
    )
    return (confirmed, True) if len(confirmed) == 1 else (left, False)


def _the_same_id(record: PersonRecord, named: frozenset[str], index: AuthorityIndex) -> frozenset[str]:
    """The one item of ``named`` with ``record``'s MusicBrainz id, if there is exactly one; else nothing."""
    found = frozenset(qid for qid in named if any(id_confirms(record, item) for item in index.entities[qid]))
    return found if len(found) == 1 else frozenset()


def _born_the_same_year(
    record: PersonRecord, named: frozenset[str], index: AuthorityIndex, performing: Performing
) -> frozenset[str]:
    """The one item of ``named`` born in ``record``'s birth year, if it also
    does what ``record`` is known for; else nothing."""
    born = {qid: item for qid in named for item in index.entities[qid] if birth_confirms(record, item)}
    if len(born) != 1:
        return frozenset()
    ((qid, item),) = born.items()
    same = performing.composes_too(record, item) or performing.fit(record, item) is not CreditFit.NONE
    return frozenset({qid}) if same else frozenset()


def _without_blanks(
    record: PersonRecord, named: frozenset[str], index: AuthorityIndex, performing: Performing
) -> frozenset[str]:
    """``named`` less the items that say nothing (no dates, not a composer,
    conductor or player), for a composer whose name is also a composer's item.

    An empty item called "Felix Mendelssohn Bartholdy" is no namesake to
    mistake him for."""

    def blank(item: PersonRecord) -> bool:
        return not (
            item.birth_years
            or item.death_years
            or item.entity_id in performing.composers
            or item.entity_id in performing.conductors
            or item.entity_id in performing.players
        )

    if not any(performing.composes_too(record, item) for qid in named for item in index.entities[qid]):
        return named
    return frozenset(qid for qid in named if not all(blank(item) for item in index.entities[qid]))


def _relevant(
    record: PersonRecord, named: frozenset[str], index: AuthorityIndex, performing: Performing
) -> frozenset[str]:
    """``named`` less the items that only perform, for a record that doesn't.

    ``wikidata_performers`` brings in every musician who shares a name with a
    credited one. A record known only for the works it wrote is not made
    ambiguous by a drummer of its name."""
    if performing.role(record) is not None:
        return named
    return frozenset(
        qid
        for qid in named
        if any(item.entity_id not in performing.only_perform for item in index.entities[qid])
    )


def _performer(
    record: PersonRecord, named: frozenset[str], index: AuthorityIndex, performing: Performing
) -> frozenset[str]:
    """The one item of ``named`` that does what ``record`` is credited with, if
    it could have performed all of it; else nothing. Two items that both do it
    stay a guess, whichever the dates favour."""
    same = [
        (qid, item) for qid in named for item in index.entities[qid] if performing.does_the_same(record, item)
    ]
    if len({qid for qid, _ in same}) != 1:
        return frozenset()
    return frozenset(qid for qid, item in same if performing.fit(record, item) is not CreditFit.NONE)


def _named(
    record: PersonRecord, index: AuthorityIndex, performing: Performing
) -> tuple[frozenset[str], bool]:
    """The QIDs to choose from for ``record``, and whether the only one left is
    confirmed because its namesakes say nothing (:func:`_without_blanks`).

    When none of them is a musician who does what ``record`` is credited with,
    another spelling of the given name may be: "Wladimir Jurowski", who conducts,
    is not the composer of that spelling but the conductor Vladimir Jurowski."""
    everyone = _relevant(record, index.lookup(record), index, performing)
    named = _without_blanks(record, everyone, index, performing)
    if performing.role(record) is not None and not any(
        performing.fit(record, item) is not CreditFit.NONE for qid in named for item in index.entities[qid]
    ):
        other = index.lookup_respelled(record) - named
        if found := _performer(record, other, index, performing):
            return found, True
    return named, len(named) == 1 < len(everyone)


@dataclass(frozen=True)
class AuthorityCandidates:
    """What the lookup found for the records without a QID."""

    pairs: list[tuple[PersonRecord, PersonRecord, str]]
    """(record, QID entity, QID) for every record that hit exactly one QID."""
    ambiguous: dict[uuid.UUID, frozenset[str]]
    """Records that hit several QIDs, with the QIDs they hit."""
    resolved: int
    """How many records hit exactly one QID (after dates singled one out)."""
    unmatched: int
    """How many records hit none."""
    dated: int = 0
    """Of ``resolved``, how many named several QIDs until their dates singled
    one out."""
    chosen: dict[uuid.UUID, str] = field(default_factory=dict[uuid.UUID, str])
    """The records whose MusicBrainz id (:func:`id_confirms`), dates
    (:func:`dates_confirm`) or concerts (:func:`_performer`) confirmed one QID,
    the only one they named or one of several, rather than only ruling the
    others out: an item left over that way may be undated itself, so it is no
    reason to refuse another."""
    performed: int = 0
    """Of ``resolved``, how many named several QIDs until what they performed
    singled one out."""


def authority_candidates(
    records: Sequence[PersonRecord], performing: Performing | None = None
) -> AuthorityCandidates:
    """Look every record without a QID up in the index of those with one."""
    performing = performing or Performing()
    index = AuthorityIndex.build(records)
    pairs: list[tuple[PersonRecord, PersonRecord, str]] = []
    ambiguous: dict[uuid.UUID, frozenset[str]] = {}
    chosen: dict[uuid.UUID, str] = {}
    resolved = unmatched = dated = performed = 0
    for record in records:
        if record.wikidata_ids:
            continue
        named, confirmed = _named(record, index, performing)
        qids = named
        if len(named) > 1:
            qids, confirmed = _fitting(record, named, index)
        if len(qids) > 1 and (born := _born_the_same_year(record, qids, index, performing)):
            qids, confirmed = born, True
        if by_id := _the_same_id(record, named, index):
            qids, confirmed = by_id, True
        elif len(qids) == 1:
            confirmed = confirmed or any(
                dates_confirm(record, item) for qid in qids for item in index.entities[qid]
            )
        by_role = _performer(record, qids, index, performing) if len(qids) > 1 else frozenset[str]()
        qids = by_role or qids
        if not qids:
            unmatched += 1
        elif len(qids) > 1:
            ambiguous[record.entity_id] = qids
        else:
            resolved += 1
            (qid,) = qids
            performed += bool(by_role)
            dated += len(named) > 1 and not by_role and not by_id
            if confirmed or by_role:
                chosen[record.entity_id] = qid
            pairs.extend((record, anchor, qid) for anchor in index.entities[qid])
    return AuthorityCandidates(
        pairs=pairs,
        ambiguous=ambiguous,
        resolved=resolved,
        unmatched=unmatched,
        dated=dated,
        chosen=chosen,
        performed=performed,
    )


@dataclass(frozen=True)
class Resolution:
    """How the person entities without a QID came out of the partition."""

    authority: int
    """In a cluster with a QID entity: resolved to an authority item, whether
    by the anchor pass or through pairwise links."""
    pairwise: int
    """In a cluster without one: resolved only against other spellings."""
    unresolved: int
    """In no cluster at all."""


def resolution(records: Sequence[PersonRecord], clusters: Sequence[frozenset[uuid.UUID]]) -> Resolution:
    """Count where every record without a QID ended up."""
    anchored = {record.entity_id for record in records if record.wikidata_ids}
    cluster_of = {member: members for members in clusters for member in members}
    authority = pairwise = unresolved = 0
    for record in records:
        if record.wikidata_ids:
            continue
        members = cluster_of.get(record.entity_id)
        if members is None:
            unresolved += 1
        elif members & anchored:
            authority += 1
        else:
            pairwise += 1
    return Resolution(authority=authority, pairwise=pairwise, unresolved=unresolved)


@dataclass(frozen=True)
class AnchorReport:
    """What anchoring on Wikidata did in one dedupe pass."""

    linked: int
    """Links the anchor pass made (counted in the pass's ``auto`` too)."""
    queued: int
    """Pairs it queued for review."""
    ambiguous: int
    """Records whose names hit several QIDs, held back from every machine link."""
    dated: int
    """Records whose names hit several QIDs but whose dates singled one out."""
    performed: int
    """Links made on what the record performed (counted in ``linked`` too)."""
    unmatched: int
    """Records whose names hit no QID, left to the pairwise pass."""
    resolution: Resolution
