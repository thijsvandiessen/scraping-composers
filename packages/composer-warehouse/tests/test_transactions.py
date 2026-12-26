"""Who commits: the passes over silver never do, so their caller can undo them."""

from collections.abc import Callable
from typing import Any

import pytest
from composer_models import Base, Entity
from composer_schema import SourceClaim
from composer_warehouse import derived
from composer_warehouse.concerts import derive_concerts
from composer_warehouse.credits import derive_credits
from composer_warehouse.derived import refresh_derived
from composer_warehouse.ensembles import anchor_ensembles
from composer_warehouse.freshness import forget_derived, record_derived
from composer_warehouse.genres import link_label_genres
from composer_warehouse.persons import apply_clusters, dedupe_persons, reset_person_links
from composer_warehouse.persons.names import refresh_person_names
from composer_warehouse.places import link_places
from composer_warehouse.recordings import derive_recordings
from composer_warehouse.testing import (
    FakeSource,
    ensemble,
    genre,
    ingest_source,
    mention,
    perf_mention,
    person,
)
from composer_warehouse.works.entities import link_work_entities
from composer_warehouse.works.links import link_works
from composer_warehouse.works.merge import merge_works
from sqlalchemy import event, func, select
from sqlalchemy.orm import Session

PASSES: tuple[Callable[[Session], Any], ...] = (
    refresh_person_names,
    link_places,
    link_label_genres,
    anchor_ensembles,
    merge_works,
    link_works,
    link_work_entities,
    derive_concerts,
    derive_recordings,
    derive_credits,
    reset_person_links,
    dedupe_persons,
    apply_clusters,
    forget_derived,
    record_derived,
)

_CONCERT = {"concert_id": "1", "date": "1985-03-01", "conductors": ["Karajan, Herbert von"]}


@pytest.fixture
def silver(session: Session) -> Session:
    """A loaded silver no pass has run over yet, with something to link."""
    ingest_source(
        session,
        FakeSource(
            records=(
                genre("Q215", "waltz"),
                ensemble(
                    "Vienna Philharmonic",
                    SourceClaim("also_known_as", value="Wiener Philharmoniker"),
                    external_id="Q900001",
                    url="https://www.wikidata.org/wiki/Q900001",
                ),
                person("Bach, Johann Sebastian", SourceClaim("citizen_of", "place", "Germany", "Q183")),
            ),
            name="wikidata",
        ),
    )
    ingest_source(
        session,
        FakeSource(
            records=(
                person("Bach, J. S.", SourceClaim("has_genre", "genre", "Waltz")),
                person("Johann Sebastian Bach", SourceClaim("citizen_of", "place", "Germany")),
                person("Karajan, Herbert von"),
                ensemble("Wiener Philharmoniker", external_id="r:1"),
                mention("Brandenburg Concerto No. 3, BWV 1048", "Johann Sebastian Bach", "m1"),
                perf_mention("p1", "Ein Heldenleben", "Richard Strauss", _CONCERT),
            ),
            name="berlinphil",
        ),
    )
    return session


def _contents(session: Session) -> dict[str, list[str]]:
    return {
        table.name: sorted(repr(tuple(row)) for row in session.execute(select(table)))
        for table in Base.metadata.sorted_tables
    }


def _count_commits(session: Session) -> list[Session]:
    commits: list[Session] = []
    event.listen(session, "after_commit", commits.append)
    return commits


@pytest.mark.parametrize("run", PASSES, ids=lambda run: run.__name__)
def test_a_pass_leaves_the_commit_to_its_caller(silver: Session, run: Callable[[Session], Any]) -> None:
    before = _contents(silver)
    commits = _count_commits(silver)

    run(silver)

    assert not commits
    silver.rollback()
    assert _contents(silver) == before


def test_passes_in_a_row_are_undone_together(silver: Session) -> None:
    before = _contents(silver)

    for run in PASSES:
        run(silver)

    # each pass saw what the ones before it wrote, uncommitted
    assert _contents(silver) != before
    silver.rollback()
    assert _contents(silver) == before


def test_what_a_caller_had_pending_survives_a_pass(silver: Session) -> None:
    # these passes expire the session, which drops changes that were not flushed
    for run in (link_label_genres, merge_works, reset_person_links):
        entity = silver.scalars(select(Entity).where(Entity.kind == "ensemble")).first()
        assert entity is not None
        entity.label = f"renamed before {run.__name__}"
        run(silver)
        assert entity.label == f"renamed before {run.__name__}"


def test_a_failing_refresh_keeps_the_passes_that_finished(
    silver: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(_session: Session) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(derived, "anchor_ensembles", broken)
    with pytest.raises(RuntimeError, match="boom"):
        refresh_derived(silver)
    silver.rollback()

    linked = select(func.count(Entity.id)).where(Entity.canonical_entity_id.is_not(None))
    assert silver.scalar(linked.where(Entity.kind == "genre")) == 1
    assert silver.scalar(linked.where(Entity.kind == "ensemble")) == 0
