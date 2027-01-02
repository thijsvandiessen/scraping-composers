"""The post-hoc person dedupe pass.

Blocks the person entities by surname, scores every pair in a block with the
trained Fellegi-Sunter model, and records the decision as a ``PersonMatch``
row: pairs above the auto cut-point are links, middling pairs are queued for
review, the rest are ignored. Re-running is idempotent — a pair that already
has a ``PersonMatch`` is skipped.

Scoring decides pairs; :mod:`cluster` decides *groups*. Once every pair is
recorded the pass rebuilds the whole partition from the surviving links and
writes one canonical per cluster, so ``Entity.canonical_entity_id`` is always a
single hop to a cluster canonical and never a link in a chain.

The pairwise pass is preceded by an anchor pass (:mod:`authority`, #205): a
record whose names hit exactly one Wikidata item's label or alias is scored
against that item first. One whose names hit several items is narrowed by its
dates (an item from another lifetime is ruled out, and one whose birth and
death years it shares is chosen) and by what it performed; if several still fit it is
held back from every machine link, since picking one namesake would be a guess. The pairwise
pass still runs over everything, for the records no item names.

A record is linked to an item of exactly its name below the auto threshold too,
when that item does what the record is credited with (conducts, or plays the same
instrument) and was alive at every concert (:mod:`performing`). A link the model
would make is queued for review instead when the credits rule the item out.

Before clustering, :mod:`catalogues` adds the links the names alone cannot make: two
compatible entities holding the same number in one composer's catalogue (the
surname-only "Mozart" and "Wolfgang Amadeus Mozart" both holding K. 550).

:mod:`teachers` then links a record to the item of exactly its name that has a
teacher or pupil in common with it, which is often all an item says about someone.

:mod:`constraints` gets a veto over that partition. Two records carrying
distinct Wikidata QIDs or distinct MusicBrainz ids are two people unless
corroboration says otherwise, and the constraint is enforced against the whole
cluster — so a merge is refused even when the score that proposed it came from
a third record.

Scores are posterior probabilities from :mod:`fellegi_sunter`, and the pass
builds term-frequency tables over the corpus before it starts, so sharing a
rare surname counts for far more than sharing a common one. Without that table
the model still runs but treats ``Smith`` and ``Sonnenfeld`` alike, which is
the failure #173 was filed about.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any, cast

from composer_models import Entity, PersonMatch
from sqlalchemy import CursorResult, Delete, Update, delete, select, update
from sqlalchemy.orm import Session

from . import catalogues, teachers
from .authority import METHOD as AUTHORITY_METHOD
from .authority import AnchorReport, authority_candidates, resolution
from .cluster import Clustering, Edge, build_clusters
from .compare import respelled_as
from .constraints import Constraints, authorities_in_conflict, authority_constraints, corroborated
from .corpus import PersonRecord, build_corpus, candidate_pairs, load_records
from .extract import PersonName, suffix_of
from .match import REVIEW_THRESHOLD, PersonProfile, PersonScorer, classify, default_model, pairings
from .namesakes import namesake_pairs
from .performing import CreditFit, Performing, load_performing

log = logging.getLogger(__name__)

FLUSH_BATCH = 1000

CREDIT_SCORE = 0.99
"""The score of a link made on what the record performed: a verdict, not a
posterior. The weakest an auto-link can carry, so any the model is surer of is
clustered first."""

# Decisions a human made, which a re-run must never discard.
HUMAN_STATUSES = ("accepted", "rejected")


def _given_length(name: PersonName) -> int:
    """Total spelled-out length of the given names — so "Johann Sebastian"
    counts as fuller than the initials "J. S." (same token count)."""
    return sum(len(token) for token in name.given)


def _canonical_and_duplicate(a: PersonRecord, b: PersonRecord) -> tuple[PersonRecord, PersonRecord]:
    """The fuller name (most spelled-out given names; id tie-break) is canonical.

    This orients the ``PersonMatch`` row — the audit trail of what was scored
    against what. Which entity a cluster actually points at is decided later,
    once, by :func:`_cluster_canonical` over the whole membership.
    """
    la, lb = _given_length(a.name), _given_length(b.name)
    if la != lb:
        return (a, b) if la > lb else (b, a)
    return (a, b) if str(a.entity_id) < str(b.entity_id) else (b, a)


@dataclass
class _DedupeState:
    """Scorer, the pairs already decided, and progress counters for one pass."""

    session: Session
    scorer: PersonScorer
    decided: set[tuple[uuid.UUID, uuid.UUID]]
    performing: Performing
    auto: int = 0
    review: int = 0
    catalogue: int = 0
    taught: int = 0
    pending: int = 0
    ambiguous: int = 0
    # pairs this pass queued for review, so an upgrade can take one back
    queued: set[tuple[uuid.UUID, uuid.UUID]] = field(default_factory=set[tuple[uuid.UUID, uuid.UUID]])
    # pairs this pass linked, by score (or a shared teacher) and by catalogue, so a demotion can be counted
    linked: set[tuple[uuid.UUID, uuid.UUID]] = field(default_factory=set[tuple[uuid.UUID, uuid.UUID]])
    catalogued: set[tuple[uuid.UUID, uuid.UUID]] = field(default_factory=set[tuple[uuid.UUID, uuid.UUID]])
    # pairs the anchor pass decided, so a demotion can be counted
    anchored: set[tuple[uuid.UUID, uuid.UUID]] = field(default_factory=set[tuple[uuid.UUID, uuid.UUID]])
    anchor_linked: int = 0
    anchor_queued: int = 0
    # links made on what the record performed (counted in auto too)
    performed: int = 0
    # pairs the model would link but the record's credits rule out (counted in review too)
    ruled_out: int = 0
    # records whose names hit several Wikidata items: no machine link may stand
    held: frozenset[uuid.UUID] = frozenset()
    # records whose dates or concerts confirm one of those items: no link to another may stand
    chosen: dict[uuid.UUID, str] = field(default_factory=dict[uuid.UUID, str])


def _record_decision(
    state: _DedupeState,
    a: PersonRecord,
    b: PersonRecord,
    scored: tuple[float, str, str],
    *,
    anchor: bool = False,
) -> None:
    value, method, status = scored
    canonical, duplicate = _canonical_and_duplicate(a, b)
    key = (duplicate.entity_id, canonical.entity_id)
    if key in state.decided:
        return
    state.session.add(
        PersonMatch(
            entity_id=duplicate.entity_id,
            canonical_entity_id=canonical.entity_id,
            score=value,
            # The prefix says how the pair was found; classify() has already
            # read the levels, so it may cost the tail of a long method.
            method=f"{AUTHORITY_METHOD}+{method}"[:50] if anchor else method,
            status=status,
        )
    )
    state.decided.add(key)
    if status == "auto_linked":
        state.auto += 1
        state.linked.add(key)
    else:
        state.review += 1
        state.queued.add(key)
    if anchor:
        state.anchored.add(key)
        if status == "auto_linked":
            state.anchor_linked += 1
        else:
            state.anchor_queued += 1
    state.pending += 1
    if state.pending % FLUSH_BATCH == 0:
        state.session.flush()


def _credit_link(fit: CreditFit, value: float, method: str) -> bool:
    """Whether their credits settle a pair the model left below the auto threshold.

    Only for exactly the same name and years that don't disagree. Concerts
    within the item's lifetime are enough by themselves, however common the
    name. Recordings alone are not, so there the model must at least think the
    pair worth a review.
    """
    given, *years = method.split("+")
    # Alive at every concert, one name and one instrument outweigh a birth year
    # some source has a few years off ("Marilyn Horne", 1929 and 1934).
    agree = (":exact", ":close", ":distant") if fit is CreditFit.DATED else (":exact", ":close")
    if given != "given:exact" or any(not year.endswith(agree) for year in years):
        return False
    return fit is CreditFit.DATED or (fit is CreditFit.PLAUSIBLE and value >= REVIEW_THRESHOLD)


def _composer_link(state: _DedupeState, a: PersonRecord, b: PersonRecord, value: float, method: str) -> bool:
    """Whether being a composer settles a pair the model left for review.

    ``b`` is the only Wikidata item of exactly ``a``'s name and a composer, as
    ``a`` is. Of the records with dates to check that against, 98% agree with
    the item (see ``MODEL.md``).
    """
    given, *years = method.split("+")
    return (
        given == "given:exact"
        and all(year.endswith((":exact", ":close")) for year in years)
        and value >= REVIEW_THRESHOLD
        and state.performing.composes_too(a, b)
        and not state.performing.rules_out(a, b, by_name=False)
    )


SIMILAR_GIVEN = 0.7
"""How alike two given names must be to be one name spelled two ways, for two
people of one surname born and dead in the same years. Below it are relatives
and strangers ("Ray Brown", "Earle Brown")."""


def _same_life(a: PersonRecord, b: PersonRecord, method: str) -> bool:
    """Whether a pair is one person whose given name is spelled two ways
    ("Jozeph Bonnet", "Joseph Bonnet"): the same surname, the same years of
    birth and death, and much the same given names."""
    if method != "given:conflict+born:exact+died:exact" or (a.wikidata_ids and b.wikidata_ids):
        return False
    if not (a.birth_sources and b.birth_sources and a.name.surname == b.name.surname):
        return False
    first, second = sorted((" ".join(a.name.given), " ".join(b.name.given)))
    alike = SequenceMatcher(None, first, second).ratio()
    return alike >= SIMILAR_GIVEN


RESPELLED = "respelled"
"""Prefix of the method of a pair scored with its given names in one spelling."""


def _score_respelled(
    state: _DedupeState, a: PersonRecord, b: PersonRecord, *, anchor: bool
) -> tuple[float, str] | None:
    """The score of a pair whose given names are one name in two spellings
    ("Aleksandr", "Alexandr"), with them spelled alike; None for any other pair.

    The aliases are tried for an anchor pair only: there the lookup already
    found the two names to be the same."""
    names = pairings(a.profile(), b.profile()) if anchor else [(a.name, b.name)]
    best: tuple[float, str] | None = None
    for ours, theirs in names:
        if (alike := respelled_as(ours, theirs)) is None:
            continue
        found = state.scorer.score(
            PersonProfile(ours, a.birth_year, (), a.death_year),
            PersonProfile(alike, b.birth_year, (), b.death_year),
        )
        best = found if best is None else max(best, found)
    return best


def _junior_of(a: PersonRecord, b: PersonRecord, method: str) -> bool:
    """Whether only one of two otherwise equal names says "Jr." or "Sr.", with no
    dates to tell the father from the son."""
    return method == "given:prefix" and suffix_of(a.name) != suffix_of(b.name)


def _ruled_out(performing: Performing, a: PersonRecord, b: PersonRecord, method: str) -> bool:
    """Whether one of the pair is a Wikidata item the other's credits rule out."""
    if bool(a.wikidata_ids) == bool(b.wikidata_ids):
        return False
    record, item = (b, a) if a.wikidata_ids else (a, b)
    return performing.rules_out(record, item, by_name="+" not in method)


def _decide_pair(
    state: _DedupeState,
    a: PersonRecord,
    b: PersonRecord,
    *,
    anchor: bool = False,
) -> None:
    """Score one pair and record the decision (link, queue for review, or skip).

    What ``a`` performed counts towards the item ``b`` (anchor pairs only), and
    what either performed against a link to an item it can't be (every pair).
    """
    if (a.entity_id, b.entity_id) in state.decided or (b.entity_id, a.entity_id) in state.decided:
        return
    value, method = state.scorer.score(a.profile(), b.profile())
    status = classify(value, method)
    prefix = ""
    if (
        status != "auto_linked"
        and (again := _score_respelled(state, a, b, anchor=anchor))
        and again[0] > value
    ):
        value, method = again
        status, prefix = classify(value, method), f"{RESPELLED}+"
    if anchor and status != "auto_linked" and _credit_link(state.performing.fit(a, b), value, method):
        value, method, status = CREDIT_SCORE, f"{state.performing.role(a)}+{method}", "auto_linked"
        state.performed += 1
    elif anchor and status != "auto_linked" and _composer_link(state, a, b, value, method):
        value, method, status = CREDIT_SCORE, f"composer+{method}", "auto_linked"
    elif status != "auto_linked" and _same_life(a, b, method):
        value, method, status = CREDIT_SCORE, "same_life+given:conflict", "auto_linked"
    elif status == "auto_linked" and (_junior_of(a, b, method) or _ruled_out(state.performing, a, b, method)):
        status = "needs_review"
        state.ruled_out += 1
    if status == "distinct":
        return
    _record_decision(state, a, b, (value, prefix + method, status), anchor=anchor)


def _rows_affected(session: Session, statement: Delete | Update) -> int:
    """Run a bulk DML statement and report how many rows it touched.

    ``synchronize_session=False`` keeps SQLAlchemy from trying to reconcile the
    identity map row by row; :func:`reset_person_links` expires it wholesale
    afterwards instead.
    """
    result = session.execute(statement.execution_options(synchronize_session=False))
    return cast("CursorResult[Any]", result).rowcount


def reset_person_links(session: Session) -> tuple[int, int]:
    """Discard every machine-made person link, keeping human decisions.

    The broken scorer's output is already in the database — the pass ran during
    the 2026-08-25 rebuild and auto-linked hundreds of thousands of pairs on the
    ``initials`` rule that #173 showed to be ~81% wrong. Re-running the pass
    alone would not undo them: ``dedupe_persons`` skips any pair that already
    has a ``PersonMatch``, so the old verdicts would simply be preserved.

    This clears the way for a clean re-run. ``accepted``/``rejected`` rows are
    reviewed by a human and survive, along with the links they justify — the
    same rows ``rebuild_silver`` carries across a rebuild.

    Returns ``(matches deleted, entities unlinked)``.
    """
    # Only an *accepted* match justifies keeping a link; a rejected one is a
    # human saying these are different people.
    accepted = select(PersonMatch.entity_id).where(
        PersonMatch.status == "accepted", PersonMatch.entity_id == Entity.id
    )
    deleted = _rows_affected(
        session,
        delete(PersonMatch).where(PersonMatch.status.not_in(HUMAN_STATUSES)),
    )
    unlinked = _rows_affected(
        session,
        update(Entity)
        .where(Entity.kind == "person", Entity.canonical_entity_id.is_not(None), ~accepted.exists())
        .values(canonical_entity_id=None),
    )
    session.flush()
    # The bulk statements bypassed the identity map; drop any stale Entity or
    # PersonMatch still loaded so a dedupe run in the same session sees the reset.
    session.expire_all()
    log.info("reset %d machine person match(es), unlinked %d entity/ies", deleted, unlinked)
    return deleted, unlinked


def _canonical_rank(record: PersonRecord) -> tuple[bool, bool, int, int, str]:
    """Sort key for :func:`_cluster_canonical`; the smallest ranks first."""
    return (
        not record.wikidata_ids,
        not record.musicbrainz_ids,
        -len(record.sources),
        -_given_length(record.name),
        str(record.entity_id),
    )


def _cluster_canonical(members: frozenset[uuid.UUID], records: dict[uuid.UUID, PersonRecord]) -> uuid.UUID:
    """The best-evidenced member: a Wikidata anchor, then a MusicBrainz one,
    then the most sources, then the fullest given names, then the id.

    Evidence comes before name length because gold shows the canonical's label,
    and the fullest name in a big cluster is often a noisy one: "Wolfgang
    Amadeus A. Mozart" outspells the Q254 "Wolfgang Amadeus Mozart" by an
    initial (#379). An anchored entity carries the authority's own label.

    Chosen once from the whole cluster. Picking a canonical per pair was what
    let one group point at two different entities, since each pair only ever
    saw the two names in front of it.
    """
    return min(members, key=lambda entity_id: _canonical_rank(records[entity_id]))


def _cluster_edges(session: Session) -> tuple[list[Edge], list[tuple[uuid.UUID, uuid.UUID]]]:
    """The links to cluster, and the pairs that must not end up together.

    ``auto_linked`` is the model's verdict and ``accepted`` a human's; both are
    links. ``rejected`` is a human saying "not the same person", which becomes
    a cannot-link so the pair cannot be reunited by a transitive merge either.
    So does a performer split off from the person whose name they share
    (:mod:`.namesakes`). The corpus carries no human rows at all today; the
    other cannot-links that actually bind come from :mod:`constraints`.
    """
    links: list[Edge] = []
    barred: list[tuple[uuid.UUID, uuid.UUID]] = []
    rows = session.execute(
        select(
            PersonMatch.entity_id, PersonMatch.canonical_entity_id, PersonMatch.score, PersonMatch.status
        ).where(PersonMatch.status.in_(("auto_linked", "accepted", "rejected")))
    )
    for entity_id, canonical_id, score, status in rows:
        if status == "rejected":
            barred.append((entity_id, canonical_id))
        else:
            links.append(Edge(a=entity_id, b=canonical_id, score=score))
    barred.extend(namesake_pairs(session))
    return links, barred


def _link_shared_works(
    state: _DedupeState,
    records: list[PersonRecord],
    method_name: str,
    keys: dict[uuid.UUID, set[tuple[str, str]]],
) -> int:
    """Record the links shared catalogue numbers or titles make (see
    :mod:`.catalogues`), and return how many.

    Weighed against the partition the scored links make so far, so it runs
    after them. A pair the model only queued for review is upgraded to a link;
    a pair a human decided is left alone.
    """
    links, rejected = _cluster_edges(state.session)
    constraints = authority_constraints(records, links)
    made = 0
    found = catalogues.catalogue_links(
        records,
        keys,
        links,
        [*rejected, *constraints.cannot_link],
    )
    by_id = {record.entity_id: record for record in records}
    for a, b, count in found:
        key = _record_evidence(state, by_id[a], by_id[b], f"{method_name}:{count}", catalogues.SCORE)
        if key is not None:
            state.catalogued.add(key)
            state.catalogue += 1
            made += 1
    state.session.flush()
    return made


def _record_evidence(
    state: _DedupeState, a: PersonRecord, b: PersonRecord, method: str, score: float
) -> tuple[uuid.UUID, uuid.UUID] | None:
    """Link a pair on evidence other than its names, unless it is already decided.

    A pair the model only queued for review is upgraded; a link, or a human's
    decision, is left alone. Returns the pair if this linked it."""
    canonical, duplicate = _canonical_and_duplicate(a, b)
    existing = state.session.scalars(
        select(PersonMatch).where(
            ((PersonMatch.entity_id == a.entity_id) & (PersonMatch.canonical_entity_id == b.entity_id))
            | ((PersonMatch.entity_id == b.entity_id) & (PersonMatch.canonical_entity_id == a.entity_id))
        )
    ).first()
    if existing is not None:
        if existing.status != "needs_review":
            return None
        existing.status, existing.score, existing.method = "auto_linked", score, method
        if (existing.entity_id, existing.canonical_entity_id) in state.queued:
            state.review -= 1
        return existing.entity_id, existing.canonical_entity_id
    key = (duplicate.entity_id, canonical.entity_id)
    state.session.add(
        PersonMatch(
            entity_id=duplicate.entity_id,
            canonical_entity_id=canonical.entity_id,
            score=score,
            method=method,
            status="auto_linked",
        )
    )
    state.decided.add(key)
    return key


def _link_shared_teachers(state: _DedupeState, records: list[PersonRecord]) -> None:
    """Link each record to the item of its name it shares a teacher or pupil with
    (see :mod:`.teachers`).

    That item is then the record's chosen one: its name no longer hits several,
    and only its links to the others are queued."""
    links, rejected = _cluster_edges(state.session)
    constraints = authority_constraints(records, links)
    found = teachers.teacher_links(
        records,
        teachers.teaching_relations(state.session),
        links,
        [*rejected, *constraints.cannot_link],
    )
    settled: set[uuid.UUID] = set()
    for record, item, count in found:
        (qid,) = item.wikidata_ids
        if state.chosen.setdefault(record.entity_id, qid) != qid:
            continue
        settled.add(record.entity_id)
        key = _record_evidence(state, record, item, f"{teachers.METHOD}:{count}", teachers.SCORE)
        if key is None:
            continue
        state.linked.add(key)
        state.auto += 1
        state.taught += 1
        if key in state.anchored:
            state.anchor_linked += 1
            state.anchor_queued -= 1
    state.held -= settled
    state.session.flush()


def _rival_authorities(record: PersonRecord, partners: list[PersonRecord]) -> bool:
    """Whether ``partners`` hold two authority ids ``record`` cannot both be.

    Only an authority ``record`` carries no id of its own counts: a record with
    its own QID is already kept apart from a second QID by the cannot-links.
    """
    for i, p in enumerate(partners):
        for q in partners[i + 1 :]:
            authorities = authorities_in_conflict(p, q)
            if not authorities or corroborated(p, q):
                continue
            if any(not _ids(record, authority) for authority in authorities):
                return True
    return False


def _ids(record: PersonRecord, authority: str) -> frozenset[str]:
    return record.wikidata_ids if authority == "wikidata" else record.musicbrainz_ids


def _held_back(
    state: _DedupeState, entity_id: uuid.UUID, links: list[PersonMatch], by_id: dict[uuid.UUID, PersonRecord]
) -> bool:
    """Whether every machine link of ``entity_id`` must go back to review."""
    if entity_id in state.held:
        return True
    record = by_id.get(entity_id)
    if record is None or len(links) < 2:
        return False
    others = [
        by_id[other]
        for row in links
        if (other := row.canonical_entity_id if row.entity_id == entity_id else row.entity_id) in by_id
    ]
    return _rival_authorities(record, others)


def _namesake_links(
    state: _DedupeState, entity_id: uuid.UUID, links: list[PersonMatch], by_id: dict[uuid.UUID, PersonRecord]
) -> list[PersonMatch]:
    """The links of ``entity_id`` to a Wikidata item other than the one confirmed for it."""
    qid = state.chosen.get(entity_id)
    if qid is None:
        return []
    found: list[PersonMatch] = []
    for row in links:
        other = by_id.get(row.canonical_entity_id if row.entity_id == entity_id else row.entity_id)
        if other is not None and other.wikidata_ids and qid not in other.wikidata_ids:
            found.append(row)
    return found


def _count_demotion(state: _DedupeState, key: tuple[uuid.UUID, uuid.UUID]) -> None:
    """Move a demoted link from this pass's link counts to its review count."""
    if key in state.anchored and key in state.linked:
        state.anchor_linked -= 1
        state.anchor_queued += 1
    if key in state.catalogued:
        state.catalogue -= 1
    elif key in state.linked:
        state.auto -= 1
    else:
        return  # an earlier pass's link: not in this pass's counts
    state.review += 1


def _demote_ambiguous_links(state: _DedupeState, records: list[PersonRecord]) -> None:
    """Queue, rather than link, a record that would link to two authority items.

    A bare "Strauss" or an undated "Johann Strauss" scores alike against
    Johann Strauss I, II and III. The cannot-links keep the three apart, but
    left alone the record would still be attached to whichever scored highest
    — a guess between namesakes, which is exactly what an auto-link must not
    be. So when a record's machine links reach two distinct, uncorroborated
    QIDs (or MusicBrainz ids) it holds none of, every machine link it has goes
    back to the review queue, and only a human can pick the namesake (#202).

    The same goes for a record whose names alone hit several Wikidata items
    (``state.held``, #205), whatever its links happen to reach: a link to one
    of them, or to a spelling linked to one, is that same guess.

    A record whose dates or concerts confirm one of those items (``state.chosen``) has only
    its links to the *other* items queued; the rest are then judged as usual.
    """
    by_id = {record.entity_id: record for record in records}
    rows = list(state.session.scalars(select(PersonMatch).where(PersonMatch.status == "auto_linked")))
    partners: dict[uuid.UUID, list[PersonMatch]] = {}
    for row in rows:
        partners.setdefault(row.entity_id, []).append(row)
        partners.setdefault(row.canonical_entity_id, []).append(row)
    demoted: set[int] = set()
    for entity_id, links in partners.items():
        namesakes = _namesake_links(state, entity_id, links, by_id)
        demoted.update(row.id for row in namesakes)
        rest = [row for row in links if row not in namesakes]
        if _held_back(state, entity_id, rest, by_id):
            # A namesake reached only by respelling a name does not cast doubt
            # on the item that spells it the same way.
            respelled = [row for row in rest if RESPELLED in (row.method or "")]
            as_written = [row for row in rest if row not in respelled]
            if as_written and not _held_back(state, entity_id, as_written, by_id):
                rest = respelled
            demoted.update(row.id for row in rest)
    for row in rows:
        if row.id in demoted:
            row.status = "needs_review"
            _count_demotion(state, (row.entity_id, row.canonical_entity_id))
    state.ambiguous = len(demoted)
    state.session.flush()


@dataclass(frozen=True)
class Partition:
    """The person partition and the authority constraints that shaped it."""

    clustering: Clustering
    constraints: Constraints


@dataclass(frozen=True)
class DedupeResult:
    """What one pass decided: the pair counts, and the partition they produced.

    The refusals live on ``partition``, and they are part of the pass's result
    rather than a detail of it: a cannot-link firing on a pair the model scored
    above the auto threshold is a report about the model.
    """

    auto: int
    review: int
    partition: Partition
    # what anchoring on Wikidata did (see :mod:`.authority`)
    anchor: AnchorReport
    # of ``auto``, the links shared works made: a catalogue number or a title (see :mod:`.catalogues`)
    catalogue: int = 0
    # how many of those rest on a title alone, before any was held back
    titles: int = 0
    # links sent back to review because they reached two namesakes' authority ids
    ambiguous: int = 0


def apply_clusters(session: Session) -> Partition:
    """Rebuild every person link from the clusters the recorded links imply.

    Every member of a cluster is pointed straight at that cluster's canonical
    and every other person entity is unlinked, so the pointer graph is a
    partition: one hop to a root, no chains, no cycles. Gold relies on this —
    ``_selection._resolve_roots`` reads the column as a dict rather than
    walking it.

    Rebuilding the whole partition rather than patching the pairs that changed
    is what keeps it consistent: one new link can join two existing clusters,
    the canonical of the merged group is not necessarily the canonical of
    either, and a cannot-link can only be checked against a whole group.
    """
    entities = {
        entity.id: entity for entity in session.scalars(select(Entity).where(Entity.kind == "person"))
    }
    records = {record.entity_id: record for record in load_records(session, list(entities.values()))}
    links, rejected = _cluster_edges(session)
    constraints = authority_constraints(list(records.values()), links)
    clustering = build_clusters(links, [*rejected, *constraints.cannot_link])

    wanted: dict[uuid.UUID, uuid.UUID | None] = {}
    for members in clustering.clusters:
        canonical = _cluster_canonical(members, records)
        for member in members:
            wanted[member] = None if member == canonical else canonical
    for entity_id, entity in entities.items():
        target = wanted.get(entity_id)
        if entity.canonical_entity_id != target:
            entity.canonical_entity_id = target
    session.flush()
    log.info(
        "%d cluster(s), %d member(s), largest %d; %d merge(s) refused, "
        "%d authority conflict(s) discharged as corroborated",
        len(clustering.clusters),
        clustering.members,
        clustering.largest,
        len(clustering.refused),
        len(constraints.discharged),
    )
    return Partition(clustering=clustering, constraints=constraints)


def dedupe_persons(session: Session) -> DedupeResult:
    """Run the dedupe pass over every person entity.

    Writes the matches and links but leaves the commit to the caller, so a pass
    that fails part-way can be rolled back whole.
    """
    entities = list(session.scalars(select(Entity).where(Entity.kind == "person")))
    records = load_records(session, entities)
    scorer = PersonScorer(default_model(), build_corpus(records))
    log.info("deduping %d person record(s)", len(records))

    performing = load_performing(session)
    state = _DedupeState(
        session=session,
        scorer=scorer,
        # two people of one name, split apart by their dates, are no pair to score
        decided={
            *session.execute(select(PersonMatch.entity_id, PersonMatch.canonical_entity_id)),
            *namesake_pairs(session),
        },
        performing=performing,
    )

    candidates = authority_candidates(records, performing)
    state.held = frozenset(candidates.ambiguous)
    state.chosen = candidates.chosen
    for record, anchor, _qid in candidates.pairs:
        _decide_pair(state, record, anchor, anchor=True)
    log.info(
        "anchor pass: %d record(s) name one wikidata item (%d of them by dates, %d by what they performed), "
        "%d several, %d none",
        candidates.resolved,
        candidates.dated,
        candidates.performed,
        len(candidates.ambiguous),
        candidates.unmatched,
    )

    for a, b in candidate_pairs(records):
        _decide_pair(state, a, b)

    session.flush()
    _link_shared_works(state, records, catalogues.METHOD, catalogues.composer_keys(session))
    titles = _link_shared_works(state, records, catalogues.TITLE_METHOD, catalogues.composer_titles(session))
    _link_shared_teachers(state, records)
    _demote_ambiguous_links(state, records)
    partition = apply_clusters(session)
    anchor = AnchorReport(
        linked=state.anchor_linked,
        queued=state.anchor_queued,
        ambiguous=len(candidates.ambiguous),
        dated=candidates.dated,
        performed=state.performed,
        unmatched=candidates.unmatched,
        resolution=resolution(records, partition.clustering.clusters),
    )
    log.info(
        "anchored %d link(s) on wikidata (%d by what they performed; %d queued, %d record(s) ambiguous); "
        "without a QID: %d resolved to an item, %d pairwise only, %d unresolved",
        anchor.linked,
        anchor.performed,
        anchor.queued,
        anchor.ambiguous,
        anchor.resolution.authority,
        anchor.resolution.pairwise,
        anchor.resolution.unresolved,
    )
    log.info(
        "auto-linked %d (%d on shared catalogue numbers or titles, %d on a shared teacher or pupil), "
        "queued %d for review (%d link(s) held back as ambiguous between namesakes, "
        "%d by what the person performed)",
        state.auto + state.catalogue,
        state.catalogue,
        state.taught,
        state.review,
        state.ambiguous,
        state.ruled_out,
    )
    return DedupeResult(
        auto=state.auto + state.catalogue,
        review=state.review,
        partition=partition,
        catalogue=state.catalogue,
        titles=titles,
        ambiguous=state.ambiguous,
        anchor=anchor,
    )
