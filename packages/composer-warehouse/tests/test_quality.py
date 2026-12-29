"""The silver quality report: what each check counts, and when one counts as worse."""

from dataclasses import replace

from composer_schema import SourceClaim
from composer_warehouse.quality import Finding, measure, regressions
from composer_warehouse.testing import FakeSource, ingest_source, mention, person
from sqlalchemy.orm import Session


def _measured(session: Session) -> dict[str, float]:
    return {finding.name: finding.value for finding in measure(session)}


def test_measure_counts_each_defect(session: Session) -> None:
    ingest_source(
        session,
        FakeSource(
            (
                # two sources each give a fine lifespan, but of two namesakes:
                # nothing to refuse at ingest, a conflict once pooled
                person("Alexander Varlamov", SourceClaim("born_on", value="1904")),
                person("Bach [the organist], Johann Christoph"),
                person("A"),
                replace(person("x" * 201), kind="work"),
                person(
                    "Bad Dates", SourceClaim("born_on", value="1800"), SourceClaim("died_on", value="1700")
                ),
                mention("Symphony No. 1", "Alexander Varlamov", external_id="m1"),
            ),
            name="one",
        ),
    )
    ingest_source(
        session,
        FakeSource((person("Alexander Varlamov", SourceClaim("died_on", value="1848")),), name="two"),
    )

    measured = _measured(session)
    assert measured["dates.death_before_birth"] == 1
    assert measured["dates.implausible_lifespan"] == 0
    assert measured["labels.person_markup"] == 1
    assert measured["labels.person_too_short"] == 1
    assert measured["labels.too_long"] == 1
    assert measured["labels.placeholder_person"] == 0
    assert measured["claims.duplicate"] == 0
    assert measured["rejected.death_before_birth"] == 2
    assert measured["mentions.needs_review_share.one"] == measured["mentions.needs_review_share"]


def test_an_empty_silver_measures_zero(session: Session) -> None:
    measured = _measured(session)
    assert measured["mentions.needs_review_share"] == 0.0
    assert not any(name.startswith("rejected.") for name in measured)


def test_regressions_names_gated_checks_that_got_worse() -> None:
    findings = [
        Finding("labels.too_long", 3, ""),
        Finding("labels.person_markup", 1, ""),
        Finding("mentions.needs_review_share", 0.305, "", tolerance=0.01),
        Finding("rejected.future_date", 9, "", gated=False),
        Finding("labels.new_check", 5, ""),
    ]
    baseline = {
        "labels.too_long": 2,
        "labels.person_markup": 4,
        "mentions.needs_review_share": 0.30,
        "rejected.future_date": 1,
    }
    assert [f.name for f in regressions(findings, baseline)] == ["labels.too_long"]
    assert regressions(findings, {}) == []
