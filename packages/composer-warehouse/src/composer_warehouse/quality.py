"""The silver quality report: fixed checks that count what is wrong in silver.

Each check measures one known defect: people with no plausible lifespan,
markup left in a person's name, a claim stored twice, a work mention still
waiting for review. :func:`measure` runs them all. :func:`regressions` compares
a measurement with an earlier one (the ``quality`` command keeps them in the
pipeline history) and names the gated checks that got worse, so a load that
lets a new kind of mess in fails where it happens, not weeks later in gold.

A check that is not gated is reported but never fails: the ``rejected.*``
counts grow whenever a source sends something the ingest checks refuse
(:mod:`.ingestion.validate`), which is those checks working.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from composer_models import Claim, Entity, RawWorkMention, RejectedClaim, Source
from composer_schema import SourceClaim
from sqlalchemy import ColumnElement, case, func, or_, select
from sqlalchemy.orm import Session

from .ingestion.entities import PLACEHOLDER_PERSON_KEYS
from .ingestion.validate import (
    DEATH_BEFORE_BIRTH,
    FUTURE_DATE,
    IMPLAUSIBLE_LIFESPAN,
    LIFE_DATES,
    UNREADABLE_DATE,
    check_claims,
)

#: A person label longer than this is a page or a list, not a name.
MAX_LABEL = 200
#: A person label this short ("A", "G4") names no one recognisably.
MIN_PERSON_LABEL = 2
#: How far a share may rise before it counts as worse: a load of new data
#: moves it a little either way.
SHARE_TOLERANCE = 0.01


@dataclass(frozen=True)
class Finding:
    """One check's measurement."""

    name: str
    value: float
    description: str
    gated: bool = True
    tolerance: float = 0.0


def _life_dates(session: Session) -> list[Finding]:
    """Life-date claims, read the way the ingest checks read them, but pooled
    over every source of an entity: two sources disagreeing, or two namesakes
    merged into one entity, shows up here and not at ingest."""
    by_entity: dict[object, list[SourceClaim]] = defaultdict(list)
    for subject, predicate, value in session.execute(
        select(Claim.subject_id, Claim.predicate, Claim.value).where(Claim.predicate.in_(LIFE_DATES))
    ):
        by_entity[subject].append(SourceClaim(predicate, value=value))
    claims: dict[str, int] = defaultdict(int)
    entities: dict[str, int] = defaultdict(int)
    for entity_claims in by_entity.values():
        reasons = check_claims(entity_claims)
        for reason in reasons:
            if reason in (UNREADABLE_DATE, FUTURE_DATE):
                claims[reason] += 1
        for reason in {DEATH_BEFORE_BIRTH, IMPLAUSIBLE_LIFESPAN}.intersection(reasons):
            entities[reason] += 1
    return [
        Finding("dates.unreadable", claims[UNREADABLE_DATE], "life-date claims that name no year"),
        Finding("dates.future", claims[FUTURE_DATE], "life-date claims after this year"),
        Finding(
            "dates.death_before_birth",
            entities[DEATH_BEFORE_BIRTH],
            "entities with a date that ends before every date at the other end of the lifespan",
        ),
        Finding(
            "dates.implausible_lifespan",
            entities[IMPLAUSIBLE_LIFESPAN],
            "entities with a date that fits no date at the other end of the lifespan",
        ),
    ]


def _count(session: Session, *where: ColumnElement[bool]) -> int:
    return session.scalar(select(func.count()).select_from(Entity).where(*where)) or 0


def _labels(session: Session) -> list[Finding]:
    person = Entity.kind == "person"
    markup = or_(
        Entity.label.contains("["),
        Entity.label.contains("http"),
        Entity.label.contains("^"),
    )
    return [
        Finding(
            "labels.person_markup",
            _count(session, person, markup),
            "person labels still carrying markup: brackets, a URL, IMSLP's @…^ note",
        ),
        Finding(
            "labels.person_too_short",
            _count(session, person, func.length(func.trim(Entity.label)) <= MIN_PERSON_LABEL),
            f"person labels of {MIN_PERSON_LABEL} characters or fewer",
        ),
        Finding(
            "labels.too_long",
            _count(session, func.length(Entity.label) > MAX_LABEL),
            f"labels over {MAX_LABEL} characters, of any kind",
        ),
        Finding(
            "labels.placeholder_person",
            _count(session, person, Entity.dedup_key.in_(PLACEHOLDER_PERSON_KEYS)),
            "people named by a placeholder (Anonymous, Traditional, Various)",
        ),
    ]


def _duplicate_claims(session: Session) -> Finding:
    groups = (
        select((func.count() - 1).label("extra"))
        .select_from(Claim)
        .group_by(
            Claim.subject_id,
            Claim.predicate,
            Claim.object_id,
            Claim.value,
            Claim.qualifiers,
            Claim.source_id,
        )
        .having(func.count() > 1)
        .subquery()
    )
    extra = session.scalar(select(func.coalesce(func.sum(groups.c.extra), 0))) or 0
    return Finding("claims.duplicate", extra, "claim rows that repeat one the same source already made")


def _mentions(session: Session) -> list[Finding]:
    rows = session.execute(
        select(
            Source.name,
            func.count(),
            func.sum(case((RawWorkMention.match_status == "needs_review", 1), else_=0)),
        )
        .join(Source, Source.id == RawWorkMention.source_id)
        .group_by(Source.name)
    ).all()
    total = sum(count for _, count, _ in rows)
    waiting = sum(review or 0 for _, _, review in rows)
    findings = [
        Finding(
            "mentions.needs_review_share",
            round(waiting / total, 4) if total else 0.0,
            "share of work mentions still waiting for review",
            tolerance=SHARE_TOLERANCE,
        )
    ]
    findings += [
        Finding(
            f"mentions.needs_review_share.{name}",
            round((review or 0) / count, 4),
            f"share of {name}'s work mentions still waiting for review",
            tolerance=SHARE_TOLERANCE,
        )
        for name, count, review in sorted(rows)
        if count
    ]
    return findings


def _rejected(session: Session) -> list[Finding]:
    rows = session.execute(
        select(RejectedClaim.reason, func.count())
        .group_by(RejectedClaim.reason)
        .order_by(RejectedClaim.reason)
    )
    return [
        Finding(f"rejected.{reason}", count, f"claims ingest refused as {reason}", gated=False)
        for reason, count in rows
    ]


def measure(session: Session) -> list[Finding]:
    """Every check, measured against silver as it stands."""
    return [
        *_life_dates(session),
        *_labels(session),
        _duplicate_claims(session),
        *_mentions(session),
        *_rejected(session),
    ]


def regressions(findings: Sequence[Finding], baseline: Mapping[str, float]) -> list[Finding]:
    """The gated findings that got worse than ``baseline`` by more than their
    tolerance. A check the baseline lacks (new, or a new source) passes: it has
    nothing to be worse than yet."""
    return [
        finding
        for finding in findings
        if finding.gated
        and finding.name in baseline
        and finding.value > baseline[finding.name] + finding.tolerance
    ]
