"""Cross-source ingest caches shared by runs in a row (#136).

``rebuild_silver`` ingests every source on one session, and loading the
entity keys and work candidates afresh for each one rescans every entity and
re-reads every work title per source. :class:`IngestCaches` is loaded once and
carried from run to run instead; these tests pin that what a run sees is still
exactly what a fresh load would have given it.
"""

import uuid
from typing import Any

import pytest
from composer_models import RawWorkMention
from composer_schema import EntityDocument, WorkMentionDocument
from composer_warehouse.ingestion import IngestCaches, ingest_documents, load_caches
from composer_warehouse.testing import FakeSource, mention, perf_mention, person
from composer_warehouse.works import WorkFeatures
from sqlalchemy import select
from sqlalchemy.orm import Session

MOZART = "Mozart, Wolfgang Amadeus"

Snapshot = tuple[
    dict[tuple[str, str], uuid.UUID],
    dict[uuid.UUID, str],
    dict[uuid.UUID | None, dict[uuid.UUID, WorkFeatures]],
]


def snapshot(caches: IngestCaches) -> Snapshot:
    """The caches' contents, comparable whatever order the candidates are in."""
    groups = {
        key: {candidate.work_id: candidate.features for candidate in candidates}
        for key, candidates in caches.work_candidates.groups.items()
        if candidates
    }
    return dict(caches.entities_by_key), dict(caches.work_premieres), groups


def ingest(
    session: Session,
    caches: IngestCaches | None,
    source: str,
    *records: EntityDocument | WorkMentionDocument,
    fail_after: int | None = None,
) -> str:
    fake = FakeSource(
        records=records, name=source, base_url=f"https://{source}.example", fail_after=fail_after
    )
    return ingest_documents(session, fake.name, fake.base_url, fake.fetch(), caches).status


def in_step(session: Session, caches: IngestCaches) -> bool:
    """Whether ``caches``, brought up to date as the next run would, hold what
    a fresh load reads."""
    caches.sync(session)
    return snapshot(caches) == snapshot(load_caches(session))


def test_shared_caches_hold_what_a_fresh_load_would_after_each_run(session: Session) -> None:
    caches = load_caches(session)
    raw: dict[str, Any] = {"opus_catalogue_number": "K.550", "premiere": {"date": "1788"}}
    assert ingest(session, caches, "imslp_works", perf_mention("w1", "Symphony in G minor", MOZART, raw)) == (
        "completed"
    )
    # The candidate was built from the mention (its raw catalogue field
    # included); a fresh load re-reads it from the stored title and identifiers.
    assert in_step(session, caches)

    assert ingest(session, caches, "other", mention("Grosse g-Moll-Sinfonie KV 550", MOZART, "o1")) == (
        "completed"
    )
    assert in_step(session, caches)
    other = session.scalars(select(RawWorkMention).where(RawWorkMention.external_id == "o1")).one()
    assert other.match_method == "catalogue"


def test_a_rename_rereads_the_works_of_the_renamed_composer(session: Session) -> None:
    """Catalogue numbers are read for the composer, so relabelling a composer
    changes how its works' titles read on the next load."""
    caches = load_caches(session)
    ingest(
        session,
        caches,
        "a",
        person("W. A. M.", external_id="a:p"),
        mention("Symphony K. 550", "W. A. M.", "a1"),
    )
    assert in_step(session, caches)
    before = snapshot(caches)

    ingest(session, caches, "a", person(MOZART, external_id="a:p"))
    assert caches.renamed_entities
    assert in_step(session, caches)
    assert snapshot(caches) != before


def test_the_next_run_matches_against_what_an_earlier_run_created(session: Session) -> None:
    caches = load_caches(session)
    ingest(session, caches, "a", person(MOZART), mention("Symphony No. 40 in G minor K. 550", MOZART, "a1"))
    ingest(session, caches, "b", person(MOZART), mention("Symphony No. 40 (K.550)", MOZART, "b1"))

    works = {m.external_id: m.work_id for m in session.scalars(select(RawWorkMention))}
    assert works["a1"] == works["b1"]
    assert len(caches.entities_by_key) == len(load_caches(session).entities_by_key)


def test_an_opus_a_work_gains_is_carried_to_the_next_run(session: Session) -> None:
    """``remember_opus`` gives a work matched by its title the opus the mention
    states; the next source must see that work as a fresh load would."""
    caches = load_caches(session)
    composer = "Duparc, Henri"
    ingest(session, caches, "a", mention("Six Romances (1893)", composer, "a1"))
    ingest(session, caches, "b", mention("6 Romances, Op. 57", composer, "b1"))
    assert in_step(session, caches)

    ingest(session, caches, "c", mention("6 Romances, Op. 38", composer, "c1"))
    works = {m.external_id: m.work_id for m in session.scalars(select(RawWorkMention))}
    assert works["b1"] == works["a1"]
    assert works["c1"] != works["a1"]
    assert in_step(session, caches)


@pytest.mark.parametrize("fail_after", [0, 1])
def test_a_failed_run_leaves_the_caches_to_be_reloaded(session: Session, fail_after: int) -> None:
    caches = load_caches(session)
    status = ingest(
        session,
        caches,
        "a",
        mention("Symphony No. 40 K. 550", MOZART, "a1"),
        mention("Requiem K. 626", MOZART, "a2"),
        fail_after=fail_after,
    )
    assert status == "failed"
    assert caches.stale

    assert ingest(session, caches, "b", mention("Requiem in D minor", MOZART, "b1")) == "completed"
    assert not caches.stale
    assert in_step(session, caches)
