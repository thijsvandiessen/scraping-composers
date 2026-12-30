"""Tests for rebuilding the silver database from the bucket."""

import json
import uuid
from collections.abc import Callable
from pathlib import Path

import pytest
from composer_bronze.bucket import LocalBucket, SnapshotManifest
from composer_bronze.scraper import Scraper
from composer_build import build_target, read_build_manifest
from composer_models import (
    Claim,
    Concert,
    Entity,
    PersonMatch,
    RawWorkMention,
    Recording,
    Source,
    Work,
    WorkIdentifier,
    WorkLink,
    WorkTitle,
)
from composer_models.db import get_engine, init_db
from composer_models.normalize import event_uuid
from composer_models.testing import PostgresTestDatabase, requires_postgres
from composer_models.testing import pg_database as pg_database
from composer_schema import SourceClaim
from composer_warehouse.derived import refresh_derived
from composer_warehouse.ingestion import state as ingestion_state
from composer_warehouse.rebuild import (
    NothingToReplayError,
    rebuild_silver,
    replayable_sources,
)
from composer_warehouse.testing import FakeSource, genre, ingest_source, mention, perf_mention, person
from composer_warehouse.works import load_candidates
from sqlalchemy import create_engine, delete, select, text
from sqlalchemy.orm import Session

ARCHIVE = ("archive", "https://archive.example")
BERLINPHIL = ("berlinphil", "https://bp.example")
BASE_URLS: dict[str, str] = dict([ARCHIVE, BERLINPHIL])


def base_url_for(source: str) -> str:
    """Stand-in for the CLI/admin resolver: empty for a source it doesn't know."""
    return BASE_URLS.get(source, "")


def _born(year: str) -> tuple[SourceClaim, ...]:
    return (SourceClaim("born_on", value=year),)


def _lifetime(born: str, died: str) -> tuple[SourceClaim, ...]:
    return SourceClaim("born_on", value=born), SourceClaim("died_on", value=died)


def _seed_bucket(bucket: LocalBucket) -> None:
    archive = FakeSource(
        records=(
            # The dates are what make these pairs decidable: the linkage model
            # weighs evidence rather than matching on names alone, so a bare
            # "Beethoven" or an initialled "Bach, J.S." needs corroboration
            # before it is auto-linked (or even raised for review).
            person(
                "Bach, Johann Sebastian",
                SourceClaim("has_profession", "profession", "composer"),
                *_lifetime("1685", "1750"),
            ),
            person("Bach, J.S.", *_lifetime("1685", "1750"), external_id="a:bach-short"),
            person("Beethoven, Ludwig van", *_born("1770"), external_id="a:beethoven"),
            person("Beethoven", *_born("1770"), external_id="a:beethoven-short"),
            person("Mozart, Wolfgang Amadeus", *_born("1756"), external_id="a:mozart"),
            person("Mozart", *_born("1756"), external_id="a:mozart-short"),
            # similar-but-not-identical titles: the second scores in the review band
            mention("Songs of a Wayfarer", "Mahler, Gustav", "m1"),
            mention("Songs of a Traveller", "Mahler, Gustav", "m2"),
        ),
        name=ARCHIVE[0],
        base_url=ARCHIVE[1],
    )
    berlinphil = FakeSource(
        records=(
            perf_mention(
                "perf:1-1",
                "Ein Heldenleben",
                "Richard Strauss",
                {"concert_id": "1", "date": "1985-03-01", "conductors": ["Karajan, Herbert von"]},
            ),
            person("Karajan, Herbert von", external_id="bp:karajan"),
        ),
        name=BERLINPHIL[0],
        base_url=BERLINPHIL[1],
    )
    for source in (archive, berlinphil):
        Scraper(source).fetch_to_bucket(bucket)


def _session(db_path: Path) -> Session:
    return Session(create_engine(f"sqlite:///{db_path}"))


def test_rebuild_replays_bucket_with_full_fidelity(tmp_path: Path) -> None:
    bucket = LocalBucket(tmp_path / "bucket")
    _seed_bucket(bucket)
    db_path = tmp_path / "silver.db"

    stats = rebuild_silver(bucket, f"sqlite:///{db_path}", "silver", base_url_for)

    assert stats.sources_replayed == 2
    assert stats.records_seen == 10
    with _session(db_path) as silver:
        # claims exist only in the bucket documents; their presence proves the
        # replay used the full documents, not just the stored records
        bach = silver.scalars(select(Entity).where(Entity.label == "Johann Sebastian Bach")).one()
        profession = silver.scalars(select(Claim).where(Claim.subject_id == bach.id)).all()
        assert any(c.predicate == "has_profession" for c in profession)
        # the derivation passes ran: dedupe auto-linked the initials pair, concerts exist
        short = silver.scalars(select(Entity).where(Entity.label == "J.S. Bach")).one()
        assert short.canonical_entity_id == bach.id
        assert silver.scalars(select(Concert)).one().date == "1985-03-01"
    assert stats.persons_auto_linked == 1
    assert stats.concerts == 1
    manifest = read_build_manifest(db_path)
    assert manifest is not None and manifest.status == "completed"
    assert not Path(f"{db_path}.tmp").exists()
    # every phase timed, in the order it ran: each source's load first, the swap last
    phases = list(manifest.phases)
    assert [p for p in phases if p.startswith("load.")] == ["load.archive", "load.berlinphil"]
    assert phases.index("dedupe_persons") < phases.index("derived.concerts") < phases.index("swap")
    assert phases[-1] == "swap"


def test_rebuild_preserves_human_decisions(tmp_path: Path) -> None:
    bucket = LocalBucket(tmp_path / "bucket")
    _seed_bucket(bucket)
    db_path = tmp_path / "silver.db"
    rebuild_silver(bucket, f"sqlite:///{db_path}", "silver", base_url_for)

    # simulate the human review decisions the CLI records
    with _session(db_path) as silver:
        beethoven_pair = silver.scalars(
            select(PersonMatch)
            .join(Entity, Entity.id == PersonMatch.entity_id)
            .where(PersonMatch.status == "needs_review", Entity.label == "Beethoven")
        ).one()
        beethoven_pair.status = "accepted"  # person-review --accept
        beethoven_pair.entity.canonical_entity_id = beethoven_pair.canonical_entity_id
        mozart_pair = silver.scalars(
            select(PersonMatch)
            .join(Entity, Entity.id == PersonMatch.entity_id)
            .where(PersonMatch.status == "needs_review", Entity.label == "Mozart")
        ).one()
        mozart_pair.status = "rejected"  # person-review --reject
        mozart_id, mozart_canonical_id = mozart_pair.entity_id, mozart_pair.canonical_entity_id

        # review --new: create a distinct work from the flagged mention
        flagged = silver.scalars(
            select(RawWorkMention).where(RawWorkMention.match_status == "needs_review")
        ).one()
        new = Work(
            id=uuid.uuid4(),
            composer_entity_id=flagged.composer_entity_id,
            canonical_title=flagged.raw_title,
            title_key="songs of a traveller",
        )
        silver.add(new)
        flagged.work_id = new.id
        flagged.match_status = "manual_matched"
        flagged.match_method = "manual"
        silver.commit()

    stats = rebuild_silver(bucket, f"sqlite:///{db_path}", "silver", base_url_for)

    assert stats.person_decisions_applied == 2
    assert stats.person_decisions_dropped == 0
    assert stats.work_decisions_applied == 1
    with _session(db_path) as silver:
        # accepted: the link is back
        beethoven_short = silver.scalars(select(Entity).where(Entity.label == "Beethoven")).one()
        assert beethoven_short.canonical_entity_id is not None
        # rejected: remembered, not re-proposed, not linked
        mozart_rows = silver.scalars(
            select(PersonMatch).where(
                PersonMatch.entity_id == mozart_id,
                PersonMatch.canonical_entity_id == mozart_canonical_id,
            )
        ).all()
        assert [m.status for m in mozart_rows] == ["rejected"]
        mozart = silver.scalars(select(Entity).where(Entity.label == "Mozart")).one()
        assert mozart.canonical_entity_id is None
        # manual work match: re-created (fresh uuid) and re-linked, with the alias
        traveller = silver.scalars(
            select(RawWorkMention).where(RawWorkMention.raw_title == "Songs of a Traveller")
        ).one()
        assert traveller.match_status == "manual_matched"
        work = silver.get(Work, traveller.work_id)
        assert work is not None and work.title_key == "songs of a traveller"
        aliases = silver.scalars(select(WorkTitle.title_key).where(WorkTitle.work_id == work.id)).all()
        assert "songs of a traveller" in aliases


def test_rebuild_preserves_a_decision_on_a_performer_split_from_a_namesake(tmp_path: Path) -> None:
    """That person exists only once the credits are derived (see persons.namesakes)."""
    raw = {"concert_id": "1", "date": "1936-03-01", "conductors": ["Joseph Schuster"]}
    records = (
        person("Joseph Schuster", *_lifetime("1748", "1812")),
        person("J. Schuster", external_id="bp:short"),
        perf_mention("perf:1-1", "Ein Heldenleben", "Richard Strauss", raw),
    )
    bucket = LocalBucket(tmp_path / "bucket")
    Scraper(FakeSource(records=records, name=BERLINPHIL[0], base_url=BERLINPHIL[1])).fetch_to_bucket(bucket)
    db_path = tmp_path / "silver.db"
    rebuild_silver(bucket, f"sqlite:///{db_path}", "silver", base_url_for)

    with _session(db_path) as silver:
        ids = {key: entity_id for key, entity_id in silver.execute(select(Entity.dedup_key, Entity.id))}
        performer, short = ids["joseph schuster|performer"], ids["j schuster"]
        silver.execute(delete(PersonMatch))
        silver.add(
            PersonMatch(
                entity_id=short, canonical_entity_id=performer, score=1.0, method="manual", status="accepted"
            )
        )
        silver.commit()

    stats = rebuild_silver(bucket, f"sqlite:///{db_path}", "silver", base_url_for)

    assert (stats.person_decisions_applied, stats.person_decisions_dropped) == (1, 0)
    with _session(db_path) as silver:
        # the spelling a source reported is the better evidenced of the two
        assert silver.get_one(Entity, performer).canonical_entity_id == short


def test_rebuild_drops_decisions_for_vanished_entities(tmp_path: Path) -> None:
    bucket = LocalBucket(tmp_path / "bucket")
    _seed_bucket(bucket)
    db_path = tmp_path / "silver.db"
    rebuild_silver(bucket, f"sqlite:///{db_path}", "silver", base_url_for)

    with _session(db_path) as silver:
        # an accepted pair for entities no source reports (anymore)
        ghost, ghost_canonical = uuid.uuid4(), uuid.uuid4()
        silver.add(Entity(id=ghost, kind="person", dedup_key="ghost", label="Ghost"))
        silver.add(Entity(id=ghost_canonical, kind="person", dedup_key="ghost g", label="Ghost, Gone"))
        silver.add(
            PersonMatch(
                entity_id=ghost,
                canonical_entity_id=ghost_canonical,
                score=1.0,
                method="manual",
                status="accepted",
            )
        )
        silver.commit()

    stats = rebuild_silver(bucket, f"sqlite:///{db_path}", "silver", base_url_for)

    assert stats.person_decisions_dropped == 1
    with _session(db_path) as silver:
        assert silver.scalar(select(Entity.id).where(Entity.label == "Ghost")) is None


def test_rebuild_failure_keeps_old_database(tmp_path: Path) -> None:
    bucket = LocalBucket(tmp_path / "bucket")
    _seed_bucket(bucket)
    db_path = tmp_path / "silver.db"
    rebuild_silver(bucket, f"sqlite:///{db_path}", "silver", base_url_for)

    # a "complete" documents snapshot whose records are garbage: the replay must
    # fail. It has to look like a document (``_type: entity``) to be picked up at
    # all — a snapshot of any other ``_type`` is a raw-pages one and is skipped.
    bucket.write_records("archive", "run-bad", [{"_type": "entity", "ingested_at": "not-a-date"}])
    manifest = SnapshotManifest.start("archive", "run-bad")
    bucket.write_manifest(manifest.completed(record_count=1))

    with pytest.raises(RuntimeError, match="replaying archive .*run-bad.* failed"):
        rebuild_silver(bucket, f"sqlite:///{db_path}", "silver", base_url_for)

    build_manifest = read_build_manifest(db_path)
    assert build_manifest is not None and build_manifest.status == "failed"
    with _session(db_path) as silver:  # the old database is untouched
        assert silver.scalar(select(Entity.id).where(Entity.label == "Johann Sebastian Bach")) is not None


def test_silver_target_rejects_urls_with_nothing_to_swap(tmp_path: Path) -> None:
    bucket = LocalBucket(tmp_path / "bucket")
    with pytest.raises(ValueError, match="sqlite file or a Postgres URL"):
        rebuild_silver(bucket, "mysql://user:pass@host/composers", "silver", base_url_for)
    with pytest.raises(ValueError, match="sqlite file or a Postgres URL"):
        build_target("sqlite://", "silver")  # in-memory: nothing to swap


def _write_pages_only(bucket: LocalBucket, source: str) -> None:
    """A crawled-but-not-yet-extracted source: a completed raw ``pages`` snapshot."""
    bucket.write_records(source, "run-1", [{"_type": "crawl", "url": "https://x.example"}])
    bucket.write_manifest(SnapshotManifest.start(source, "run-1").completed(record_count=1))


def _empty_missing(bucket: LocalBucket) -> None:
    """The bucket path doesn't exist: run from the wrong directory, say."""


def _empty_pages_only(bucket: LocalBucket) -> None:
    """Source directories exist, so ``list_sources`` is non-empty, yet nothing loads."""
    _write_pages_only(bucket, "crawled-a")
    _write_pages_only(bucket, "crawled-b")


@pytest.mark.parametrize("make_bucket", [_empty_missing, _empty_pages_only], ids=["missing", "pages-only"])
def test_rebuild_refuses_a_bucket_with_nothing_to_replay(
    tmp_path: Path, make_bucket: Callable[[LocalBucket], None]
) -> None:
    """#192: replaying zero sources would swap an empty database over silver.

    The refusal comes before ``run_build``, so the database *and* its completed
    manifest are left byte for byte as they were.
    """
    db_path = tmp_path / "silver.db"
    manifest_path = Path(f"{db_path}.manifest.json")
    seeded = LocalBucket(tmp_path / "seeded")
    _seed_bucket(seeded)
    rebuild_silver(seeded, f"sqlite:///{db_path}", "silver", base_url_for)
    database_before, manifest_before = db_path.read_bytes(), manifest_path.read_bytes()

    empty = LocalBucket(tmp_path / "empty")
    make_bucket(empty)
    with pytest.raises(NothingToReplayError, match="no source in .*empty"):
        rebuild_silver(empty, f"sqlite:///{db_path}", "silver", base_url_for)

    assert db_path.read_bytes() == database_before
    assert manifest_path.read_bytes() == manifest_before
    assert not Path(f"{db_path}.tmp").exists()


def test_rebuild_refusal_creates_no_database_on_a_first_run(tmp_path: Path) -> None:
    db_path = tmp_path / "silver.db"

    with pytest.raises(NothingToReplayError):
        rebuild_silver(LocalBucket(tmp_path / "missing"), f"sqlite:///{db_path}", "silver", base_url_for)

    assert list(tmp_path.iterdir()) == []


def test_rebuild_refuses_an_empty_explicit_source_list(tmp_path: Path) -> None:
    bucket = LocalBucket(tmp_path / "bucket")
    _seed_bucket(bucket)

    with pytest.raises(NothingToReplayError):
        rebuild_silver(bucket, f"sqlite:///{tmp_path / 'silver.db'}", "silver", base_url_for, sources=[])

    assert not (tmp_path / "silver.db").exists()


def test_rebuild_with_one_loadable_source_is_not_refused(tmp_path: Path) -> None:
    """The guard is about *zero* loadable sources, not few: one is enough, even
    beside a source with only raw pages."""
    bucket = LocalBucket(tmp_path / "bucket")
    Scraper(FakeSource(records=(person("Gardiner, John Eliot"),), name="solo")).fetch_to_bucket(bucket)
    _write_pages_only(bucket, "crawled-only")
    db_path = tmp_path / "silver.db"

    stats = rebuild_silver(bucket, f"sqlite:///{db_path}", "silver", base_url_for)

    assert stats.sources_replayed == 1
    with _session(db_path) as silver:
        assert silver.scalars(select(Entity.label)).all() == ["John Eliot Gardiner"]
    manifest = read_build_manifest(db_path)
    assert manifest is not None and manifest.status == "completed"


def test_rebuild_skips_a_snapshot_with_no_documents(tmp_path: Path) -> None:
    bucket = LocalBucket(tmp_path / "bucket")
    _seed_bucket(bucket)
    # a fetch that crashed before writing anything: nothing to load, and it must
    # not shadow the source's real snapshot
    manifest = SnapshotManifest.start("archive", "zzz-later-run")
    bucket.write_manifest(manifest.failed("boom"))
    db_path = tmp_path / "silver.db"

    stats = rebuild_silver(bucket, f"sqlite:///{db_path}", "silver", base_url_for)

    assert stats.sources_replayed == 2
    assert (
        json.loads((tmp_path / "bucket" / "archive" / "zzz-later-run" / "manifest.json").read_text())[
            "status"
        ]
        == "failed"
    )


def test_rebuild_skips_a_source_whose_snapshots_are_all_raw_pages(tmp_path: Path) -> None:
    """A crawled-but-not-yet-extracted source has nothing a replay could load.

    Regression guard for the reason ``rebuild-silver`` could not simply swap the
    registry for ``bucket.list_sources()``: without the ``documents`` filter the
    replay reaches a raw crawl snapshot and ``deserialize_document`` raises.
    """
    bucket = LocalBucket(tmp_path / "bucket")
    _seed_bucket(bucket)
    bucket.write_records("crawled-only", "run-1", [{"_type": "crawl", "url": "https://x.example"}])
    bucket.write_manifest(SnapshotManifest.start("crawled-only", "run-1").completed(record_count=1))
    db_path = tmp_path / "silver.db"

    stats = rebuild_silver(bucket, f"sqlite:///{db_path}", "silver", base_url_for)

    assert stats.sources_replayed == 2
    with _session(db_path) as silver:
        assert silver.scalar(select(Source.id).where(Source.name == "crawled-only")) is None


def test_rebuild_replays_every_bucket_source_and_every_document_run(tmp_path: Path) -> None:
    """The replay is driven by the bucket, not by a registry of scrapers.

    Both halves of the #182 regression: a source nobody passed in (a crawl
    config's extracted documents, or an orphan whose adapter was removed) is
    replayed, and a record that only ever appeared in an older snapshot is not
    dropped by taking just the newest one.
    """
    bucket = LocalBucket(tmp_path / "bucket")
    _seed_bucket(bucket)
    # "theclassicreview" is a crawl config, not a scraper: no adapter, no
    # base_url, but its extract step wrote documents under its name.
    extracted = FakeSource(records=(person("Gardiner, John Eliot"),), name="theclassicreview")
    Scraper(extracted).fetch_to_bucket(bucket)
    # a second, newer run of the same source that no longer reports Gardiner
    later = FakeSource(records=(person("Hogwood, Christopher"),), name="theclassicreview")
    Scraper(later).fetch_to_bucket(bucket, run_id="zzz-newest")
    db_path = tmp_path / "silver.db"

    stats = rebuild_silver(bucket, f"sqlite:///{db_path}", "silver", base_url_for)

    assert stats.sources_replayed == 3
    with _session(db_path) as silver:
        source = silver.scalars(select(Source).where(Source.name == "theclassicreview")).one()
        assert source.base_url == ""  # no adapter and no config: nothing to resolve
        labels = set(silver.scalars(select(Entity.label)).all())
        assert {"John Eliot Gardiner", "Christopher Hogwood"} <= labels


def test_rebuild_loads_the_cross_source_caches_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every work's title is re-read once per rebuild, not once per source
    (#136), and a work one source created is still matched by the next."""
    bucket = LocalBucket(tmp_path / "bucket")
    _seed_bucket(bucket)
    for name, title, external_id in (
        ("concerts", "Symphony No. 40 in G minor K. 550", "c1"),
        ("recordings", "Symphony No. 40 (K.550)", "r1"),
    ):
        Scraper(
            FakeSource(records=(mention(title, "Mozart, Wolfgang Amadeus", external_id),), name=name)
        ).fetch_to_bucket(bucket)
    loads: list[None] = []
    real = load_candidates
    monkeypatch.setattr(
        ingestion_state, "load_candidates", lambda session: loads.append(None) or real(session)
    )
    db_path = tmp_path / "silver.db"

    stats = rebuild_silver(bucket, f"sqlite:///{db_path}", "silver", base_url_for)

    assert stats.sources_replayed == 4
    assert len(loads) == 1
    with _session(db_path) as silver:
        mentions = {m.external_id: m for m in silver.scalars(select(RawWorkMention))}
        assert mentions["r1"].work_id == mentions["c1"].work_id
        assert mentions["r1"].match_status == "auto_matched"


def test_rebuild_produces_the_genre_set_live_ingest_does(tmp_path: Path) -> None:
    """#349's "done when": every genre keyed on its QID, and a rebuild from
    bronze — which replays the old label-only ``wikidata`` runs too — lands on
    the same genre entities and links as ingesting live did."""
    old = FakeSource(
        records=(person("Strauss, Johann", SourceClaim("has_genre", "genre", "waltz"), external_id="Q1"),),
        name="wikidata",
    )
    new = FakeSource(
        records=(
            person(
                "Strauss, Johann",
                SourceClaim("has_genre", "genre", "Waltz", object_wikidata_id="Q215"),
                external_id="Q1",
            ),
        ),
        name="wikidata",
    )
    hierarchy = FakeSource(
        records=(genre("Q215", "waltz", ("Q316930", "dance music")), genre("Q316930", "dance music")),
        name="wikidata_genres",
    )
    bucket = LocalBucket(tmp_path / "bucket")
    Scraper(old).fetch_to_bucket(bucket, run_id="2025-old")
    Scraper(new).fetch_to_bucket(bucket, run_id="2026-new")
    Scraper(hierarchy).fetch_to_bucket(bucket)

    def genres(session: Session) -> set[tuple[uuid.UUID, str, uuid.UUID | None]]:
        return {
            (e.id, e.dedup_key, e.canonical_entity_id)
            for e in session.scalars(select(Entity).where(Entity.kind == "genre"))
        }

    with init_db(get_engine("sqlite://"))() as session:
        for source in (old, new, hierarchy):
            ingest_source(session, source)
        refresh_derived(session)
        expected = genres(session)

    db_path = tmp_path / "silver.db"
    stats = rebuild_silver(bucket, f"sqlite:///{db_path}", "silver", base_url_for)

    with _session(db_path) as silver:
        assert genres(silver) == expected
        keys = {key for _, key, _ in expected}
        assert keys == {"wikidata:Q215", "wikidata:Q316930", "waltz"}
    assert stats.genres_linked == 1


def test_rebuild_links_parts_to_their_parent_work(tmp_path: Path) -> None:
    """Work links are derived state: the rebuild recreates them against the
    new (randomly numbered) works rather than carrying the old rows over."""
    bucket = LocalBucket(tmp_path / "bucket")
    catalogue = FakeSource(
        records=(
            mention("Brandenburg Concerto No. 3 in G major, BWV 1048", "Bach, Johann Sebastian", "c1"),
            mention("Allegro (From Brandenburg Concerto No. 3, BWV 1048)", "Bach, Johann Sebastian", "c2"),
        ),
        name="catalogue",
    )
    Scraper(catalogue).fetch_to_bucket(bucket)
    db_path = tmp_path / "silver.db"

    for _ in range(2):
        stats = rebuild_silver(bucket, f"sqlite:///{db_path}", "silver", base_url_for)
        assert stats.work_links == 1
    with _session(db_path) as silver:
        link = silver.scalars(select(WorkLink)).one()
        parent = silver.get(Work, link.target_work_id)
        assert parent is not None and parent.canonical_title.startswith("Brandenburg")
        assert link.relation == "part_of"


def test_rebuild_matches_works_across_a_composers_duplicate_entities(tmp_path: Path) -> None:
    """#362: the replay matches per composer entity, before any person is
    linked; the dedupe links the surname-only "Mozart" on the Köchel numbers it
    shares, and the derivations fold its K. 550 (and a composerless one) into
    Wolfgang Amadeus's."""
    bucket = LocalBucket(tmp_path / "bucket")
    wolfgang = "Mozart, Wolfgang Amadeus"
    catalogue = FakeSource(
        records=(
            mention("Symphony no. 40 in G minor K. 550", wolfgang, "c1"),
            mention("Symphony no. 41 in C major K. 551", wolfgang, "c2"),
            mention("Sinfonie in g KV 550 (1. Fassung)", wolfgang, "c3"),
            mention("Symphony No. 40 (K.550)", "Mozart", "c4"),
            mention("Symfonie nr. 40 in g kl.t., KV 550", None, "c5"),
        ),
        name="catalogue",
    )
    Scraper(catalogue).fetch_to_bucket(bucket)
    db_path = tmp_path / "silver.db"

    stats = rebuild_silver(bucket, f"sqlite:///{db_path}", "silver", base_url_for)

    assert (stats.persons_auto_linked, stats.works_merged, stats.work_links) == (1, 2, 1)
    with _session(db_path) as silver:
        kv_550 = silver.scalars(
            select(WorkIdentifier.work_id).where(WorkIdentifier.scheme == "KV", WorkIdentifier.value == "550")
        ).all()
        assert len(set(kv_550)) == 1
        link = silver.scalars(select(WorkLink)).one()
        assert (link.relation, link.target_work_id) == ("version_of", kv_550[0])


def test_rebuild_keeps_recordings_from_a_crawl_derived_source(tmp_path: Path) -> None:
    """The headline #182 symptom: a rebuild used to take recordings to zero.

    Recordings come only from LLM-extracted mentions (``_source: "llm"``,
    ``_kind: "recording"``), which only crawl-config sources produce — precisely
    the sources a registry-driven replay never opened.
    """
    bucket = LocalBucket(tmp_path / "bucket")
    _seed_bucket(bucket)
    raw = {
        "_source": "llm",
        "_kind": "recording",
        "record_key": "https://dg.example/album",
        "title": "Beethoven: Symphony No. 9",
        "label": "Deutsche Grammophon",
        "artists": [{"name": "Simon Rattle", "role": "conductor", "discipline": None}],
    }
    extracted = FakeSource(
        records=(
            perf_mention("https://dg.example/album#w0", "Symphony No. 9", "Beethoven", raw),
            person("Simon Rattle", external_id="dg:rattle"),
        ),
        name="deutschegrammophon",
    )
    Scraper(extracted).fetch_to_bucket(bucket)
    db_path = tmp_path / "silver.db"

    stats = rebuild_silver(bucket, f"sqlite:///{db_path}", "silver", base_url_for)

    assert stats.recordings == 1
    with _session(db_path) as silver:
        recording = silver.scalars(select(Recording)).one()
        assert recording.title == "Beethoven: Symphony No. 9"


def test_replayable_sources_lists_the_bucket_not_a_registry(tmp_path: Path) -> None:
    bucket = LocalBucket(tmp_path / "bucket")
    _seed_bucket(bucket)
    Scraper(FakeSource(records=(person("Anon"),), name="theclassicreview")).fetch_to_bucket(bucket)
    bucket.write_records("crawled-only", "run-1", [{"_type": "crawl"}])
    bucket.write_manifest(SnapshotManifest.start("crawled-only", "run-1").completed(record_count=1))

    replayable = replayable_sources(bucket)

    assert [name for name, _ in replayable] == ["archive", "berlinphil", "theclassicreview"]
    assert all(len(run_ids) == 1 for _, run_ids in replayable)


def test_replayable_sources_skips_a_renamed_sources_old_copy(tmp_path: Path) -> None:
    """Replayed, it would be a second source for the facts of the first (#585)."""
    bucket = LocalBucket(tmp_path / "bucket")
    Scraper(FakeSource(records=(person("Anon"),), name="concertgebouw")).fetch_to_bucket(bucket)
    # the only copy there is: better under its old name than not at all
    assert [name for name, _ in replayable_sources(bucket)] == ["concertgebouw"]

    Scraper(FakeSource(records=(person("Anon"),), name="concertgebouw_archive")).fetch_to_bucket(bucket)
    assert [name for name, _ in replayable_sources(bucket)] == ["concertgebouw_archive"]


# --------------------------------------------------------------------------
# The same rebuild, against Postgres. These prove the whole ingest → dedupe →
# derive stack is dialect-clean, and that the schema swap carries a real
# database rather than a marker table.


@requires_postgres
def test_rebuild_replays_bucket_into_postgres(tmp_path: Path, pg_database: PostgresTestDatabase) -> None:
    bucket = LocalBucket(tmp_path / "bucket")
    _seed_bucket(bucket)

    stats = rebuild_silver(bucket, pg_database.url, pg_database.silver_schema, base_url_for)

    assert stats.sources_replayed == 2
    assert stats.records_seen == 10
    assert stats.persons_auto_linked == 1
    assert stats.concerts == 1

    engine = get_engine(pg_database.url, schema=pg_database.silver_schema)
    try:
        with Session(engine) as silver:
            bach = silver.scalars(select(Entity).where(Entity.label == "Johann Sebastian Bach")).one()
            claims = silver.scalars(select(Claim).where(Claim.subject_id == bach.id)).all()
            assert any(c.predicate == "has_profession" for c in claims)
            short = silver.scalars(select(Entity).where(Entity.label == "J.S. Bach")).one()
            assert short.canonical_entity_id == bach.id
            assert silver.scalars(select(Concert)).one().date == "1985-03-01"

            # The staging schema was stamped, so the swapped-in database looks
            # migrated rather than hand-made.
            version = silver.execute(text("SELECT version_num FROM alembic_version")).scalar()
            assert version is not None

            # The concert's id is derived from its source and key, so a
            # rebuild hands out the same one the live silver had.
            concert = silver.scalars(select(Concert)).one()
            assert concert.id == event_uuid("concert", concert.source.name, concert.external_key)
    finally:
        engine.dispose()

    manifest = build_target(pg_database.url, pg_database.silver_schema).read_manifest()
    assert manifest is not None and manifest.status == "completed"


@requires_postgres
def test_rebuild_preserves_human_decisions_on_postgres(
    tmp_path: Path, pg_database: PostgresTestDatabase
) -> None:
    # collect_decisions reads the *live* schema before the staging build
    # starts; on Postgres that is a different schema, not a different file.
    bucket = LocalBucket(tmp_path / "bucket")
    _seed_bucket(bucket)
    rebuild_silver(bucket, pg_database.url, pg_database.silver_schema, base_url_for)

    engine = get_engine(pg_database.url, schema=pg_database.silver_schema)
    with Session(engine) as silver:
        beethoven_pair = silver.scalars(
            select(PersonMatch)
            .join(Entity, Entity.id == PersonMatch.entity_id)
            .where(PersonMatch.status == "needs_review", Entity.label == "Beethoven")
        ).one()
        beethoven_pair.status = "accepted"  # person-review --accept
        beethoven_pair.entity.canonical_entity_id = beethoven_pair.canonical_entity_id
        mozart_pair = silver.scalars(
            select(PersonMatch)
            .join(Entity, Entity.id == PersonMatch.entity_id)
            .where(PersonMatch.status == "needs_review", Entity.label == "Mozart")
        ).one()
        mozart_pair.status = "rejected"  # person-review --reject

        flagged = silver.scalars(
            select(RawWorkMention).where(RawWorkMention.match_status == "needs_review")
        ).one()
        new = Work(
            id=uuid.uuid4(),
            composer_entity_id=flagged.composer_entity_id,
            canonical_title=flagged.raw_title,
            title_key="songs of a traveller",
        )
        silver.add(new)
        flagged.work_id = new.id
        flagged.match_status = "manual_matched"
        flagged.match_method = "manual"
        silver.commit()
    engine.dispose()

    stats = rebuild_silver(bucket, pg_database.url, pg_database.silver_schema, base_url_for)

    assert stats.person_decisions_applied == 2
    assert stats.person_decisions_dropped == 0
    assert stats.work_decisions_applied == 1

    engine = get_engine(pg_database.url, schema=pg_database.silver_schema)
    try:
        with Session(engine) as silver:
            beethoven = silver.scalars(select(Entity).where(Entity.label == "Ludwig van Beethoven")).one()
            short = silver.scalars(select(Entity).where(Entity.label == "Beethoven")).one()
            assert short.canonical_entity_id == beethoven.id
            # the rejected pair stays rejected rather than being re-proposed
            mozart = silver.scalars(select(Entity).where(Entity.label == "Mozart")).one()
            rejected = silver.scalars(select(PersonMatch).where(PersonMatch.entity_id == mozart.id)).one()
            assert rejected.status == "rejected"
            assert mozart.canonical_entity_id is None
    finally:
        engine.dispose()
