"""Skipping the derivation passes when silver is unchanged since they last ran."""

from collections.abc import Callable

import pytest
from composer_models import DerivedState, Entity, IngestRun, PersonMatch, RawWorkMention, Source
from composer_warehouse import derived, freshness
from composer_warehouse.build import Phases
from composer_warehouse.derived import refresh_derived, refresh_stale_derived
from composer_warehouse.testing import FakeSource, ingest_source, perf_mention, person
from sqlalchemy import select
from sqlalchemy.orm import Session

_CONCERT = {"date": "2020-01-01", "conductor": "Karajan, Herbert von"}


@pytest.fixture
def silver(session: Session) -> Session:
    """A silver whose derived state has just been refreshed."""
    ingest_source(
        session,
        FakeSource(
            records=(
                person("Brahms, Johannes"),
                person("Brahms, J."),
                perf_mention("m1", "Symphony No. 1", "Brahms, Johannes", _CONCERT),
            )
        ),
    )
    refresh_derived(session)
    return session


def test_an_unchanged_silver_is_not_refreshed_again(silver: Session) -> None:
    phases = Phases()
    assert refresh_stale_derived(silver, phases) is None
    assert list(phases.seconds) == ["derived.check"]


def test_a_silver_never_derived_is_refreshed(session: Session) -> None:
    phases = Phases()
    assert refresh_stale_derived(session, phases) is not None
    assert "derived.concerts" in phases.seconds
    assert refresh_stale_derived(session) is None


def _load(session: Session) -> None:
    ingest_source(session, FakeSource(records=(person("Haydn, Joseph"),)))


def _reload_the_same(session: Session) -> None:
    ingest_source(session, FakeSource(records=(person("Brahms, Johannes"),)))


def _propose_a_person_match(session: Session) -> None:
    a, b = session.scalars(select(Entity.id).where(Entity.kind == "person").limit(2))
    session.add(PersonMatch(entity_id=a, canonical_entity_id=b, score=0.7, status="needs_review"))


def _link_a_person(session: Session) -> None:
    a, b = session.scalars(select(Entity).where(Entity.kind == "person").limit(2))
    a.canonical_entity_id = b.id


def _unmatch_a_mention(session: Session) -> None:
    mention = session.scalars(select(RawWorkMention)).one()
    mention.work_id, mention.match_status = None, "needs_review"


@pytest.mark.parametrize(
    "change", [_load, _reload_the_same, _propose_a_person_match, _link_a_person, _unmatch_a_mention]
)
def test_a_changed_silver_is_refreshed(silver: Session, change: Callable[[Session], None]) -> None:
    change(silver)
    silver.commit()
    assert refresh_stale_derived(silver) is not None
    assert refresh_stale_derived(silver) is None


def test_a_reviewers_decision_is_noticed(silver: Session) -> None:
    _propose_a_person_match(silver)
    refresh_derived(silver)
    silver.scalars(select(PersonMatch)).one().status = "rejected"
    silver.commit()
    assert refresh_stale_derived(silver) is not None


def test_changed_code_refreshes(silver: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(freshness, "_CODE", "another version")
    assert refresh_stale_derived(silver) is not None


def test_a_running_load_is_never_current(silver: Session) -> None:
    # it adds rows its run row does not show until it finishes
    source = silver.scalars(select(Source)).one()
    silver.add(IngestRun(source_id=source.id))
    silver.commit()
    assert refresh_stale_derived(silver) is not None
    assert refresh_stale_derived(silver) is not None
    assert silver.scalar(select(DerivedState)) is None


def test_a_refresh_that_fails_part_way_is_run_again(silver: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    # the inputs are unchanged, but the derived rows may be half-rewritten
    def broken(_session: Session) -> None:
        raise RuntimeError("boom")

    with monkeypatch.context() as patch:
        patch.setattr(derived, "link_works", broken)
        with pytest.raises(RuntimeError, match="boom"):
            refresh_derived(silver)
    assert refresh_stale_derived(silver) is not None
