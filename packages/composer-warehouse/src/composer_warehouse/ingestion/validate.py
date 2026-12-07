"""The checks a record's claims pass before ingest stores them.

Sources assert what they print, and some of it cannot be true: a
``classicalmusiconline`` entry dated "551-479" (Confucius, BC without the
sign), another "2024-1935" (the two years swapped), a birth in 2376. Stored,
each such claim feeds the person model a year that conflicts with every
correct source and lands in gold as a lifespan. So :func:`check_claims`
refuses them, and ingest keeps each refusal in ``rejected_claims`` with its
reason instead of dropping it, so the refusals can be counted.

Only what one record says about itself is checked here: a death before the
birth the same record gives, a date after today. Two sources disagreeing, or
two namesakes merged into one entity, is not a bad claim; the quality report
(:mod:`composer_warehouse.quality`) counts those.

A year is never guessed. "551-479" may well be BC, but "2024-1935" is the same
shape and is not, so both claims of such a record are refused and the person
keeps whatever dates other sources give.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, date, datetime

from composer_schema import SourceClaim

#: The life-date predicates the checks read.
BIRTH, DEATH = "born_on", "died_on"
LIFE_DATES = frozenset({BIRTH, DEATH})

#: Longer than anyone has lived; a record giving more names two people or a typo.
MAX_LIFESPAN = 122

# Reasons, as stored in ``rejected_claims.reason``.
UNREADABLE_DATE = "unreadable_date"
FUTURE_DATE = "future_date"
DEATH_BEFORE_BIRTH = "death_before_birth"
IMPLAUSIBLE_LIFESPAN = "implausible_lifespan"

#: A year as sources write it: "1756", "850", "-0551", with an optional
#: "-MM" or "-MM-DD", or prefixed "c." / "ca." for an approximate one.
_DATE = re.compile(r"^(?:c(?:a)?\.?\s*)?(-?\d{1,4})(?:-\d{2}(?:-\d{2})?)?$", re.IGNORECASE)


def claim_year(value: str | None) -> int | None:
    """The year a date literal names, negative for BC, or None if it names none."""
    if value is None:
        return None
    match = _DATE.match(value.strip())
    return int(match.group(1)) if match else None


def check_claims(claims: Sequence[SourceClaim], *, today: date | None = None) -> list[str | None]:
    """For each claim of one record, the reason to refuse it, or None to store it.

    The answer lines up with ``claims``. Claims other than ``born_on`` and
    ``died_on`` always pass. A record may give several of each (Wikidata
    lists alternatives); a year is refused for the lifespan only when it fits
    none of the dates at the other end, so "born 1000 or 1113, died 1148"
    loses the 1000 and keeps the rest.
    """
    this_year = (today or datetime.now(UTC).date()).year
    reasons: list[str | None] = [None] * len(claims)
    years: dict[int, int] = {}
    for i, claim in enumerate(claims):
        if claim.predicate not in LIFE_DATES:
            continue
        year = claim_year(claim.value)
        if year is None:
            reasons[i] = UNREADABLE_DATE
        elif year > this_year:
            reasons[i] = FUTURE_DATE
        else:
            years[i] = year

    births = [i for i in years if claims[i].predicate == BIRTH]
    deaths = [i for i in years if claims[i].predicate == DEATH]
    for own, others, sign in ((births, deaths, 1), (deaths, births, -1)):
        for i in own:
            # Wikidata gives alternatives ("born 1000 or 1113"): a year is
            # refused only when it fits none of the record's other end.
            spans = [sign * (years[j] - years[i]) for j in others]
            if spans and all(span < 0 or span > MAX_LIFESPAN for span in spans):
                reasons[i] = DEATH_BEFORE_BIRTH if any(span < 0 for span in spans) else IMPLAUSIBLE_LIFESPAN
    return reasons
