"""The ingest checks: life dates a record cannot mean are kept out of
``claims`` and stored in ``rejected_claims`` with their reason."""

from datetime import date

import pytest
from composer_models import Claim, RejectedClaim
from composer_schema import SourceClaim
from composer_warehouse.ingestion.validate import (
    DEATH_BEFORE_BIRTH,
    FUTURE_DATE,
    IMPLAUSIBLE_LIFESPAN,
    UNREADABLE_DATE,
    check_claims,
    claim_year,
)
from composer_warehouse.testing import FakeSource, ingest_source, person
from sqlalchemy import select
from sqlalchemy.orm import Session

TODAY = date(2026, 12, 7)


def _born(value: str) -> SourceClaim:
    return SourceClaim("born_on", value=value)


def _died(value: str) -> SourceClaim:
    return SourceClaim("died_on", value=value)


@pytest.mark.parametrize(
    ("value", "year"),
    [
        ("1756", 1756),
        ("1756-01-27", 1756),
        ("1829-03", 1829),
        ("850", 850),
        ("0991-04-09", 991),
        ("-0650", -650),
        ("c. 1601", 1601),
        ("ca.1601", 1601),
        ("unknown", None),
        ("17th century", None),
        (None, None),
    ],
)
def test_claim_year_reads_the_shapes_sources_write(value: str | None, year: int | None) -> None:
    assert claim_year(value) == year


def test_a_plausible_lifespan_passes() -> None:
    assert check_claims([_born("1756-01-27"), _died("1791-12-05")], today=TODAY) == [None, None]


def test_bc_years_written_without_a_sign_are_refused_not_guessed() -> None:
    # classicalmusiconline: Confucius "551-479", and the same shape swapped ("2024-1935")
    assert check_claims([_born("551"), _died("479")], today=TODAY) == [DEATH_BEFORE_BIRTH] * 2
    assert check_claims([_born("2024"), _died("1935")], today=TODAY) == [DEATH_BEFORE_BIRTH] * 2


def test_a_lifespan_no_one_lives_is_refused() -> None:
    assert check_claims([_born("950"), _died("1400")], today=TODAY) == [IMPLAUSIBLE_LIFESPAN] * 2


def test_only_the_alternative_that_fits_nothing_is_refused() -> None:
    # Wikidata's Jaufré Rudel: born 1000 or 1113, died 1148 or 1181
    claims = [_born("1000"), _born("1113"), _died("1148"), _died("1181")]
    assert check_claims(claims, today=TODAY) == [IMPLAUSIBLE_LIFESPAN, None, None, None]


def test_a_future_or_unreadable_date_is_refused_on_its_own() -> None:
    claims = [_born("2376"), _died("whenever"), SourceClaim("has_profession", "profession", "composer")]
    assert check_claims(claims, today=TODAY) == [FUTURE_DATE, UNREADABLE_DATE, None]


def test_a_single_date_has_nothing_to_contradict() -> None:
    assert check_claims([_born("1200")], today=TODAY) == [None]


def test_ingest_stores_a_refused_claim_apart_once(session: Session) -> None:
    source = FakeSource(
        (
            person(
                "Confucius",
                _born("551"),
                _died("479"),
                SourceClaim("has_profession", "profession", "composer"),
            ),
        )
    )
    ingest_source(session, source)
    ingest_source(session, source)  # a re-sighting stores no second refusal

    stored = {(c.predicate, c.value) for c in session.scalars(select(Claim))}
    assert ("has_profession", None) in stored
    assert not {p for p, _ in stored} & {"born_on", "died_on"}
    rejected = sorted((r.predicate, r.value, r.reason) for r in session.scalars(select(RejectedClaim)))
    assert rejected == [("born_on", "551", DEATH_BEFORE_BIRTH), ("died_on", "479", DEATH_BEFORE_BIRTH)]
