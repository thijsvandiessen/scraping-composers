"""Admin API tests using an in-memory database and a tmp_path bucket.

The Starlette TestClient runs FastAPI BackgroundTasks synchronously once the
response is returned, so a triggered fetch/load has already finished by the
time the POST call returns here — which lets us assert the completed result.
"""

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import composer_admin.build_routes as build_routes
import composer_admin.deps as admin_deps
import composer_admin.routes as admin_routes
import composer_admin.snapshots as admin_snapshots
import composer_scrapers
import pytest
from composer_admin import admin_app
from composer_bronze.bucket import LocalBucket, SnapshotManifest
from composer_build import BuildTarget, Phases
from composer_config import settings
from composer_models.db import init_db
from composer_models.testing import PostgresTestDatabase, requires_postgres
from composer_models.testing import pg_database as pg_database
from composer_schema import (
    EntityDocument,
    RefreshCadence,
    SourceAdapter,
)
from composer_scrapers import REGISTRY, FetchOptions, HttpSourceAdapter
from composer_warehouse.ingestion import create_run
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool


def _person(name: str) -> EntityDocument:
    return EntityDocument(
        id=f"id:{name}",
        url=None,
        source_name="fake",
        ingested_at=datetime(2024, 1, 1, tzinfo=UTC),
        name=name,
        raw={"id": name},
    )


class _FakeSource(SourceAdapter):
    name = "fake"
    base_url = "https://fake.example"
    cadence = RefreshCadence.MONTHLY

    def fetch(self, max_pages: int | None = None) -> Iterator[EntityDocument]:
        yield _person("Doe, Jane")
        yield _person("Smith, John")


class _ArchiveSource(SourceAdapter):
    name = "archive"
    base_url = "https://archive.example"
    cadence = RefreshCadence.STATIC

    def fetch(self, max_pages: int | None = None) -> Iterator[EntityDocument]:
        yield _person("Bach, Johann")


class _ExplodingSource(SourceAdapter):
    name = "exploding"
    base_url = "https://exploding.example"
    cadence = RefreshCadence.MONTHLY

    def fetch(self, max_pages: int | None = None) -> Iterator[EntityDocument]:
        yield _person("Doe, Jane")
        raise RuntimeError("source exploded")


@pytest.fixture
def factory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    return init_db(engine)


@pytest.fixture
def bucket_path(tmp_path: Path) -> Path:
    return tmp_path / "bucket"


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, factory, bucket_path: Path) -> Iterator[TestClient]:  # pyright: ignore[reportMissingParameterType]
    monkeypatch.setattr(admin_deps, "_session_factory", factory)
    registry = {"fake": _FakeSource(), "archive": _ArchiveSource(), "exploding": _ExplodingSource()}
    monkeypatch.setattr(admin_routes, "REGISTRY", registry)
    monkeypatch.setattr(composer_scrapers, "REGISTRY", registry)
    monkeypatch.setattr(settings, "bucket_path", str(bucket_path))

    from pydantic import SecretStr

    monkeypatch.setattr(settings, "admin_api_key", SecretStr("test-key"))
    yield TestClient(admin_app, headers={"X-Admin-Key": "test-key"})


def test_list_scrapers_reports_cadence_and_due(client: TestClient) -> None:
    r = client.get("/admin/v1/scrapers")
    assert r.status_code == 200
    by_name = {s["name"]: s for s in r.json()}
    assert by_name["fake"]["cadence"] == "monthly"
    assert by_name["fake"]["due"] is True  # never fetched, monthly cadence
    assert by_name["fake"]["last_snapshot"] is None
    assert by_name["archive"]["cadence"] == "static"
    assert by_name["archive"]["due"] is False  # static sources are never auto-due


def test_a_fetch_runs_with_the_configured_options(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: list[FetchOptions] = []

    class _HttpSource(HttpSourceAdapter[EntityDocument]):
        name = "http"
        base_url = "https://http.example"

        def fetch(self, max_pages: int | None = None) -> Iterator[EntityDocument]:
            seen.append(self.options)
            yield from ()

        def scrape(self, session: object, max_pages: int | None = None) -> Iterator[EntityDocument]:
            raise NotImplementedError

    monkeypatch.setitem(composer_scrapers.REGISTRY, "http", _HttpSource())
    monkeypatch.setattr(settings, "scraper_contact_email", "someone@example.org")
    monkeypatch.setattr(settings, "page_cache_path", str(tmp_path / "pages.db"))
    monkeypatch.setattr(settings, "performer_names_path", str(tmp_path / "names.txt"))
    assert client.post("/admin/v1/scrapers/http/fetch").status_code == 202
    monkeypatch.setattr(settings, "page_cache_enabled", False)
    assert client.post("/admin/v1/scrapers/http/fetch").status_code == 202

    names = tmp_path / "names.txt"
    assert seen == [
        FetchOptions("someone@example.org", tmp_path / "pages.db", names),
        FetchOptions("someone@example.org", None, names),
    ]


def test_fetch_writes_snapshot_and_manifest(client: TestClient, bucket_path: Path) -> None:
    r = client.post("/admin/v1/scrapers/fake/fetch")
    assert r.status_code == 202
    started = r.json()
    assert started["source"] == "fake"
    snapshot_id = started["snapshot_id"]

    ndjson = bucket_path / "fake" / snapshot_id / "records.ndjson"
    assert len(ndjson.read_text().strip().splitlines()) == 2
    manifest = json.loads((ndjson.parent / "manifest.json").read_text())
    assert manifest["status"] == "completed"
    assert manifest["record_count"] == 2

    # the fetch made the source fresh and is reported as the last snapshot
    fake = next(s for s in client.get("/admin/v1/scrapers").json() if s["name"] == "fake")
    assert fake["due"] is False
    assert fake["last_snapshot"]["id"] == snapshot_id
    assert fake["last_snapshot"]["status"] == "completed"


def test_fetch_conflicts_while_fetch_running(client: TestClient, bucket_path: Path) -> None:
    LocalBucket(bucket_path).write_manifest(SnapshotManifest.start("fake", "2026-01-01T00:00:00-abc"))
    assert client.post("/admin/v1/scrapers/fake/fetch").status_code == 409


def test_fetch_unknown_scraper_404(client: TestClient) -> None:
    assert client.post("/admin/v1/scrapers/nope/fetch").status_code == 404


def test_failed_fetch_records_failed_manifest(client: TestClient, bucket_path: Path) -> None:
    r = client.post("/admin/v1/scrapers/exploding/fetch")
    assert r.status_code == 202
    snapshot_id = r.json()["snapshot_id"]

    manifest = json.loads((bucket_path / "exploding" / snapshot_id / "manifest.json").read_text())
    assert manifest["status"] == "failed"
    assert "source exploded" in manifest["error"]

    # a failed snapshot is still loadable — everything written before the
    # failure is good data
    r = client.post(f"/admin/v1/snapshots/exploding/{snapshot_id}/process")
    assert r.status_code == 202
    run_id = r.json()["run_id"]

    detail = client.get(f"/admin/v1/runs/{run_id}")
    assert detail.status_code == 200
    data = detail.json()
    assert data["status"] == "completed"
    assert data["records_seen"] == 1
    assert data["records_new"] == 1


def test_fetch_due_starts_only_due_scrapers(client: TestClient) -> None:
    r = client.post("/admin/v1/scrapers/fetch-due")
    assert r.status_code == 200
    started = {s["source"] for s in r.json()}
    assert "fake" in started  # monthly, never fetched -> due
    assert "archive" not in started  # static -> never auto-due


def test_snapshots_lists_newest_first_and_legacy_as_unknown(client: TestClient, bucket_path: Path) -> None:
    # legacy snapshot: records.ndjson without a manifest (pre-manifest bucket)
    legacy = bucket_path / "archive" / "2026-01-01T00:00:00-legacy0"
    legacy.mkdir(parents=True)
    (legacy / "records.ndjson").write_text('{"x": 1}\n')

    client.post("/admin/v1/scrapers/fake/fetch")

    snapshots = client.get("/admin/v1/snapshots").json()
    assert [s["source"] for s in snapshots] == ["fake", "archive"]  # newest first
    assert snapshots[0]["status"] == "completed"
    assert snapshots[0]["kind"] == "documents"  # entity docs are loadable
    assert snapshots[1]["status"] == "unknown"
    assert snapshots[1]["kind"] == "pages"  # legacy record has no document _type
    assert snapshots[1]["size_bytes"] > 0


def test_process_loads_snapshot_into_db(client: TestClient) -> None:
    snapshot_id = client.post("/admin/v1/scrapers/fake/fetch").json()["snapshot_id"]

    r = client.post(f"/admin/v1/snapshots/fake/{snapshot_id}/process")
    assert r.status_code == 202
    run_id = r.json()["run_id"]

    detail = client.get(f"/admin/v1/runs/{run_id}")
    assert detail.status_code == 200
    data = detail.json()
    assert data["status"] == "completed"
    assert data["records_seen"] == 2
    assert data["records_new"] == 2


def test_process_unknown_snapshot_404(client: TestClient) -> None:
    assert client.post("/admin/v1/snapshots/fake/nope/process").status_code == 404
    assert client.post("/admin/v1/snapshots/nope/nope/process").status_code == 404


def _stale_running_snapshot(bucket_path: Path, source: str, snapshot_id: str, records: int) -> None:
    """A snapshot left behind by a killed process: pages on disk, manifest still 'running'."""
    run_dir = bucket_path / source / snapshot_id
    run_dir.mkdir(parents=True)
    (run_dir / "records.ndjson").write_text(
        "".join(f'{{"_type": "crawl", "n": {n}}}\n' for n in range(records))
    )
    (run_dir / "manifest.json").write_text(
        json.dumps(
            {
                "source": source,
                "run_id": snapshot_id,
                "status": "running",
                "started_at": "2026-01-01T00:00:00+00:00",
                "finished_at": None,
                "record_count": None,
                "error": None,
            }
        )
    )


def test_abandon_frees_a_source_stuck_on_a_dead_run(client: TestClient, bucket_path: Path) -> None:
    """A killed fetch never finalizes its manifest, so the source stays blocked
    forever; abandoning it is the way back without deleting the pages."""
    _stale_running_snapshot(bucket_path, "fake", "2026-01-01T00:00:00-stale00", records=3)
    assert client.post("/admin/v1/scrapers/fake/fetch").status_code == 409

    r = client.post("/admin/v1/snapshots/fake/2026-01-01T00:00:00-stale00/abandon")

    assert r.status_code == 200
    assert r.json()["status"] == "failed"
    assert r.json()["record_count"] == 3  # corrected to what the killed run had written
    assert "abandoned" in r.json()["error"]
    assert client.post("/admin/v1/scrapers/fake/fetch").status_code == 202


def test_list_scrapers_reports_a_stuck_snapshot_older_than_the_last(
    client: TestClient, bucket_path: Path
) -> None:
    """``last_snapshot`` alone hides a killed fetch once a newer snapshot exists,
    yet it still blocks fetching; ``running_snapshots`` is what surfaces it."""
    _stale_running_snapshot(bucket_path, "fake", "2026-01-01T00:00:00-stale00", records=3)
    newer = "2026-02-01T00:00:00-newer00"
    LocalBucket(bucket_path).write_manifest(SnapshotManifest.start("fake", newer).completed(1))

    fake = next(s for s in client.get("/admin/v1/scrapers").json() if s["name"] == "fake")

    assert fake["last_snapshot"]["id"] == newer
    assert [s["id"] for s in fake["running_snapshots"]] == ["2026-01-01T00:00:00-stale00"]
    archive = client.get("/admin/v1/scrapers/archive").json()
    assert archive["running_snapshots"] == []


def test_abandon_rejects_a_snapshot_that_is_not_running(client: TestClient) -> None:
    snapshot_id = client.post("/admin/v1/scrapers/fake/fetch").json()["snapshot_id"]

    r = client.post(f"/admin/v1/snapshots/fake/{snapshot_id}/abandon")

    assert r.status_code == 409
    assert "not running" in r.json()["detail"]


def test_abandon_unknown_snapshot_404(client: TestClient) -> None:
    assert client.post("/admin/v1/snapshots/fake/nope/abandon").status_code == 404
    assert client.post("/admin/v1/snapshots/nope/nope/abandon").status_code == 404


def test_process_conflicts_while_ingest_running(client: TestClient, factory) -> None:  # pyright: ignore[reportMissingParameterType]
    snapshot_id = client.post("/admin/v1/scrapers/fake/fetch").json()["snapshot_id"]
    # Seed an in-progress run that we never execute, so the source looks busy.
    with factory() as session:
        create_run(session, "fake", "https://fake.example")
    assert client.post(f"/admin/v1/snapshots/fake/{snapshot_id}/process").status_code == 409


def test_unknown_run_404(client: TestClient) -> None:
    assert client.get("/admin/v1/runs/999").status_code == 404


def test_gold_status_before_any_promote(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "gold_database_url", f"sqlite:///{tmp_path / 'gold.db'}")
    data = client.get("/admin/v1/gold").json()
    assert data["exists"] is False
    assert data["status"] is None


def test_promote_builds_gold_and_reports_stats(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gold_path = tmp_path / "gold.db"
    monkeypatch.setattr(settings, "gold_database_url", f"sqlite:///{gold_path}")
    # seed silver through the API: fetch + process the fake source
    snapshot_id = client.post("/admin/v1/scrapers/fake/fetch").json()["snapshot_id"]
    client.post(f"/admin/v1/snapshots/fake/{snapshot_id}/process")

    assert client.post("/admin/v1/promote").status_code == 202
    data = client.get("/admin/v1/gold").json()  # background task already ran (TestClient)
    assert data["exists"] is True
    assert data["status"] == "completed"
    # the fake source produces no mentions, so nothing qualifies for gold
    assert data["stats"]["persons_kept"] == 0
    assert data["stats"]["persons_dropped"] == 2
    # concerts were derived (into silver) and copied; none here, but reported
    assert data["stats"]["concerts"] == 0


def test_promote_conflicts_while_running(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from composer_build import BuildManifest, write_build_manifest

    gold_path = tmp_path / "gold.db"
    monkeypatch.setattr(settings, "gold_database_url", f"sqlite:///{gold_path}")
    write_build_manifest(gold_path, BuildManifest.start())
    assert client.post("/admin/v1/promote").status_code == 409


def test_promote_body_toggles_rules(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gold_path = tmp_path / "gold.db"
    monkeypatch.setattr(settings, "gold_database_url", f"sqlite:///{gold_path}")
    snapshot_id = client.post("/admin/v1/scrapers/fake/fetch").json()["snapshot_id"]
    client.post(f"/admin/v1/snapshots/fake/{snapshot_id}/process")

    # the fake persons have no performance evidence; with rule 1 off they're kept
    r = client.post("/admin/v1/promote", json={"drop_unevidenced_persons": False})
    assert r.status_code == 202
    data = client.get("/admin/v1/gold").json()
    assert data["status"] == "completed"
    assert data["stats"]["persons_kept"] == 2
    assert data["stats"]["persons_dropped"] == 0


def test_promote_body_resolves_url(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from composer_gold import PromoteConfig, PromoteStats

    calls: list[tuple[str, PromoteConfig]] = []

    def record_promote(
        session: object, gold: BuildTarget, config: PromoteConfig, phases: Phases | None = None
    ) -> PromoteStats:
        calls.append((gold.describe(), config))
        return PromoteStats()

    monkeypatch.setattr(build_routes, "promote", record_promote)
    monkeypatch.setattr(settings, "gold_database_url", f"sqlite:///{tmp_path / 'gold.db'}")

    # bodiless: configured defaults, all rules on
    assert client.post("/admin/v1/promote").status_code == 202
    # explicit values win over the defaults
    custom = f"sqlite:///{tmp_path / 'elsewhere.db'}"
    body = {"gold_url": custom, "collapse_duplicates": False}
    assert client.post("/admin/v1/promote", json=body).status_code == 202

    targets = [target for target, _ in calls]
    configs = [config for _, config in calls]
    assert targets == [str(tmp_path / "gold.db"), str(tmp_path / "elsewhere.db")]
    assert [c.collapse_duplicates for c in configs] == [True, False]
    assert all(c.drop_unevidenced_persons and c.prune_unreferenced for c in configs)


def test_promote_body_cannot_override_rule1_thresholds(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Rule 1's thresholds always come from the server's current
    rule1_config.json — the request body has no field for them."""
    from composer_gold import PersonRule1Config, PromoteConfig, PromoteStats, Rule1Config

    configs: list[PromoteConfig] = []

    def record_promote(
        session: object, gold: BuildTarget, config: PromoteConfig, phases: Phases | None = None
    ) -> PromoteStats:
        configs.append(config)
        return PromoteStats()

    monkeypatch.setattr(build_routes, "promote", record_promote)
    monkeypatch.setattr(settings, "gold_database_url", f"sqlite:///{tmp_path / 'gold.db'}")
    custom_rule1 = Rule1Config(persons=PersonRule1Config(min_concert_appearances=7))
    rule1_path = tmp_path / "rule1_config.json"
    custom_rule1.write_json(rule1_path)
    monkeypatch.setattr(build_routes, "DEFAULT_RULE1_CONFIG_PATH", str(rule1_path))

    # a body cannot smuggle rule-1 thresholds in; the server's file always wins
    assert client.post("/admin/v1/promote").status_code == 202
    assert client.post("/admin/v1/promote", json={"min_appearances": 2}).status_code == 202
    assert all(c.rule1 == custom_rule1 for c in configs)


def test_get_rule1_config_returns_current_file(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from composer_gold import EnsembleRule1Config, PersonRule1Config, Rule1Config

    rule1_path = tmp_path / "rule1_config.json"
    Rule1Config(
        persons=PersonRule1Config(min_concert_appearances=3, min_sitelinks=50),
        ensembles=EnsembleRule1Config(min_recording_appearances=2),
    ).write_json(rule1_path)
    monkeypatch.setattr(build_routes, "DEFAULT_RULE1_CONFIG_PATH", str(rule1_path))

    body = client.get("/admin/v1/rule1-config").json()

    assert body["persons"]["min_concert_appearances"] == 3
    assert body["persons"]["min_sitelinks"] == 50
    assert body["ensembles"]["min_recording_appearances"] == 2


def test_put_rule1_config_writes_file_and_is_read_back(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from composer_gold import Rule1Config

    rule1_path = tmp_path / "rule1_config.json"
    monkeypatch.setattr(build_routes, "DEFAULT_RULE1_CONFIG_PATH", str(rule1_path))

    body = {
        "persons": {
            "min_concert_appearances": 2,
            "min_recording_appearances": 1,
            "min_appearances_for_composers": 1,
            "min_works_for_composers": 2,
            "min_programmes_for_composers": 3,
            "min_sitelinks": None,
        },
        "ensembles": {"min_concert_appearances": 1, "min_recording_appearances": 4},
    }
    response = client.put("/admin/v1/rule1-config", json=body)
    assert response.status_code == 200
    assert response.json() == body

    # the file on disk now reflects the new thresholds
    on_disk = Rule1Config.from_json(rule1_path)
    assert on_disk.persons.min_appearances_for_composers == 1
    assert on_disk.persons.min_works_for_composers == 2
    assert on_disk.persons.min_programmes_for_composers == 3
    assert on_disk.ensembles.min_recording_appearances == 4
    # and a later GET reads the same values back, with no server restart needed
    assert client.get("/admin/v1/rule1-config").json() == body


def test_put_rule1_config_rejects_negative_thresholds(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(build_routes, "DEFAULT_RULE1_CONFIG_PATH", str(tmp_path / "rule1_config.json"))
    body = {
        "persons": {
            "min_concert_appearances": -1,
            "min_recording_appearances": 1,
            "min_appearances_for_composers": 0,
            "min_sitelinks": None,
        },
        "ensembles": {"min_concert_appearances": 1, "min_recording_appearances": 1},
    }
    assert client.put("/admin/v1/rule1-config", json=body).status_code == 422
    # the invalid body was never written
    assert not (tmp_path / "rule1_config.json").exists()


def test_promote_body_resolves_min_referrers(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from composer_gold import PromoteConfig, PromoteStats

    configs: list[PromoteConfig] = []

    def record_promote(
        session: object, gold: BuildTarget, config: PromoteConfig, phases: Phases | None = None
    ) -> PromoteStats:
        configs.append(config)
        return PromoteStats()

    monkeypatch.setattr(build_routes, "promote", record_promote)
    monkeypatch.setattr(settings, "gold_database_url", f"sqlite:///{tmp_path / 'gold.db'}")
    monkeypatch.setattr(settings, "gold_min_referrers", 3)

    # omitted: the configured server default; explicit value wins over it
    assert client.post("/admin/v1/promote").status_code == 202
    assert client.post("/admin/v1/promote", json={"min_referrers": 2}).status_code == 202
    assert [c.min_referrers for c in configs] == [3, 2]


def test_promote_rejects_invalid_body(client: TestClient) -> None:
    assert client.post("/admin/v1/promote", json={"min_referrers": 0}).status_code == 422
    assert client.post("/admin/v1/promote", json={"min_referrers": "abc"}).status_code == 422


def test_silver_status_before_any_rebuild(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{tmp_path}/silver.db")
    data = client.get("/admin/v1/silver").json()
    assert data["exists"] is False
    assert data["status"] is None


def test_rebuild_silver_replays_bucket_and_reports_stats(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    silver_path = tmp_path / "silver.db"
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{silver_path}")
    snapshot_id = client.post("/admin/v1/scrapers/fake/fetch").json()["snapshot_id"]
    assert snapshot_id

    assert client.post("/admin/v1/rebuild-silver").status_code == 202
    data = client.get("/admin/v1/silver").json()  # background task already ran (TestClient)
    assert data["exists"] is True
    assert data["status"] == "completed"
    assert data["stats"]["sources_replayed"] == 1
    assert data["stats"]["records_seen"] == 2


def test_rebuild_silver_replays_bucket_sources_with_no_adapter(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bucket_path: Path
) -> None:
    """#182: the replay is driven by the bucket, not by ``REGISTRY``.

    A source whose adapter is gone still has documents in the bucket under its
    own name; they used to be skipped entirely.
    """
    from composer_bronze.scraper import write_documents
    from composer_models import Source
    from composer_models.db import get_engine
    from sqlalchemy import select

    silver_path = tmp_path / "silver.db"
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{silver_path}")
    assert client.post("/admin/v1/scrapers/fake/fetch").json()["snapshot_id"]
    write_documents(LocalBucket(bucket_path), "alpha", iter([_person("Rattle, Simon")]))

    assert client.post("/admin/v1/rebuild-silver").status_code == 202
    assert client.get("/admin/v1/silver").json()["stats"]["sources_replayed"] == 2

    factory = init_db(get_engine(f"sqlite:///{silver_path}"))
    with factory() as session:
        alpha = session.scalars(select(Source).where(Source.name == "alpha")).one()
    assert alpha.base_url == ""


def test_rebuild_silver_refuses_a_bucket_with_nothing_to_replay(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bucket_path: Path
) -> None:
    """#192: 400 up front, not a 202 whose failure only reaches the server log.

    Raw ``pages`` snapshots don't count: their directories exist, but nothing
    in them loads. Nothing is started, so no manifest is written.
    """
    silver_path = tmp_path / "silver.db"
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{silver_path}")
    bucket = LocalBucket(bucket_path)
    bucket.write_records("crawled-only", "run-1", [{"_type": "crawl", "url": "https://x.example"}])
    bucket.write_manifest(SnapshotManifest.start("crawled-only", "run-1").completed(record_count=1))

    r = client.post("/admin/v1/rebuild-silver")

    assert r.status_code == 400
    assert "no source in" in r.json()["detail"]
    assert client.get("/admin/v1/silver").json()["status"] is None
    assert not silver_path.exists()


def test_rebuild_silver_conflicts_while_running(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from composer_build import BuildManifest, write_build_manifest

    silver_path = tmp_path / "silver.db"
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{silver_path}")
    write_build_manifest(silver_path, BuildManifest.start())
    assert client.post("/admin/v1/rebuild-silver").status_code == 409


def test_rebuild_silver_rejects_a_database_with_nothing_to_swap(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "database_url", "mysql://user:pass@host/composers")
    assert client.get("/admin/v1/silver").json()["exists"] is False
    r = client.post("/admin/v1/rebuild-silver")
    assert r.status_code == 400
    assert "Postgres" in r.json()["detail"]


def test_silver_status_reports_the_backend(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{tmp_path / 'silver.db'}")
    assert client.get("/admin/v1/silver").json()["backend"] == "sqlite"


def test_silver_status_degrades_when_postgres_is_unreachable(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Postgres manifest read can fail — the server is down, the credentials
    are wrong. A file-backed manifest never could, so this path is new."""

    monkeypatch.setattr(settings, "database_url", "postgresql+psycopg://u:p@127.0.0.1:1/nope")
    body = client.get("/admin/v1/silver").json()
    assert body["backend"] == "postgres"
    assert body["exists"] is False
    assert body["error"]


@pytest.fixture
def postgres_settings(
    pg_database: PostgresTestDatabase, monkeypatch: pytest.MonkeyPatch
) -> PostgresTestDatabase:
    """The app configured for Postgres, with schemas of this test's own."""
    monkeypatch.setattr(settings, "database_url", pg_database.url)
    monkeypatch.setattr(settings, "silver_schema", pg_database.silver_schema)
    monkeypatch.setattr(settings, "gold_database_url", pg_database.url)
    monkeypatch.setattr(settings, "gold_schema", pg_database.gold_schema)
    return pg_database


@requires_postgres
def test_rebuild_silver_accepts_a_postgres_database(
    client: TestClient, postgres_settings: PostgresTestDatabase
) -> None:
    from composer_build import BuildManifest, build_target

    # No 400 any more: Postgres is a supported backend, not a rejected one.
    assert client.get("/admin/v1/silver").json()["backend"] == "postgres"
    # An in-progress rebuild is still refused, now read from the Postgres manifest.
    build_target(postgres_settings.url, postgres_settings.silver_schema).write_manifest(BuildManifest.start())
    assert client.post("/admin/v1/rebuild-silver").status_code == 409


@requires_postgres
def test_promote_into_a_postgres_gold(client: TestClient, postgres_settings: PostgresTestDatabase) -> None:
    # postgres_settings points GOLD_DATABASE_URL at the test server; silver stays the
    # client's in-memory SQLite.
    snapshot_id = client.post("/admin/v1/scrapers/fake/fetch").json()["snapshot_id"]
    client.post(f"/admin/v1/snapshots/fake/{snapshot_id}/process")
    assert client.get("/admin/v1/gold").json()["exists"] is False

    assert client.post("/admin/v1/promote").status_code == 202
    data = client.get("/admin/v1/gold").json()
    assert (data["backend"], data["exists"], data["status"]) == ("postgres", True, "completed")
    assert data["stats"]["persons_dropped"] == 2


def test_promote_rejects_an_unsupported_gold_url(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "gold_database_url", "mysql://user:pass@host/gold")
    assert client.get("/admin/v1/gold").json()["backend"] == "unsupported"
    assert client.post("/admin/v1/promote").status_code == 400


def test_admin_key_guard(client: TestClient) -> None:
    # A bare client sends no X-Admin-Key header; the fixture client sends the right one.
    assert TestClient(admin_app).get("/admin/v1/scrapers").status_code == 401
    assert client.get("/admin/v1/scrapers", headers={"X-Admin-Key": "wrong"}).status_code == 401
    assert client.get("/admin/v1/scrapers").status_code == 200


def test_admin_key_unset_fails_closed(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    monkeypatch.setattr(settings, "admin_api_key", None)
    r = client.get("/admin/v1/scrapers")
    assert r.status_code == 503
    assert "ADMIN_API_KEY" in r.json()["detail"]


def test_health_is_public(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "admin_api_key", None)
    with TestClient(admin_app) as client:
        r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_fetch_due_writes_running_manifests_before_background_runs(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Eager running manifests prevent duplicate triggers while fetch-due tasks wait in queue."""
    from fastapi import BackgroundTasks

    queued: list[tuple[object, tuple[object, ...]]] = []

    def defer(self: BackgroundTasks, func: object, *args: object, **kwargs: object) -> None:
        queued.append((func, args))

    monkeypatch.setattr(BackgroundTasks, "add_task", defer)

    first = client.post("/admin/v1/scrapers/fetch-due")
    assert first.status_code == 200
    started = {s["source"] for s in first.json()}
    assert {"fake", "exploding"} <= started
    assert len(queued) == len(started)

    # Before any background task runs, a second fetch-due or fetch sees the eager running manifests.
    assert client.post("/admin/v1/scrapers/fetch-due").json() == []
    assert client.post("/admin/v1/scrapers/fake/fetch").status_code == 409


def test_eager_adapter_error_finalizes_running_manifest(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, bucket_path: Path
) -> None:
    """If an adapter raises before streaming begins, the eager running manifest still flips to failed."""

    class _EagerFailSource(SourceAdapter):
        name = "eagerfail"
        base_url = "https://eagerfail.example"
        cadence = RefreshCadence.MONTHLY

        def fetch(self, max_pages: int | None = None) -> Iterator[EntityDocument]:
            raise RuntimeError("boom before generator")

    monkeypatch.setitem(composer_scrapers.REGISTRY, "eagerfail", _EagerFailSource())
    r = client.post("/admin/v1/scrapers/eagerfail/fetch")
    assert r.status_code == 202
    snapshot_id = r.json()["snapshot_id"]

    manifest = json.loads((bucket_path / "eagerfail" / snapshot_id / "manifest.json").read_text())
    assert manifest["status"] == "failed"
    assert "boom before generator" in manifest["error"]


def test_process_background_unexpected_error_marks_run_failed(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unexpected non-IngestError failures in background processing must not strand IngestRun in running."""
    snapshot_id = client.post("/admin/v1/scrapers/fake/fetch").json()["snapshot_id"]

    def crash(*args: object, **kwargs: object) -> None:
        raise OSError("corrupt bucket file")

    monkeypatch.setattr(admin_snapshots, "execute_run", crash)

    r = client.post(f"/admin/v1/snapshots/fake/{snapshot_id}/process")
    assert r.status_code == 202
    run_id = r.json()["run_id"]

    detail = client.get(f"/admin/v1/runs/{run_id}").json()
    assert detail["status"] == "failed"
    assert "corrupt bucket file" in detail["error"]
    assert detail["finished_at"] is not None


def test_promote_refresh_derived_failure_is_recorded_in_gold_manifest(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A failure in refresh_derived before promote() runs is still surfaced via GET /admin/v1/gold."""
    monkeypatch.setattr(settings, "gold_database_url", f"sqlite:///{tmp_path / 'gold.db'}")

    def broken_refresh(_session: object, phases: Phases | None = None) -> None:
        raise RuntimeError("derived refresh exploded")

    monkeypatch.setattr(build_routes, "refresh_stale_derived", broken_refresh)

    assert client.post("/admin/v1/promote").status_code == 202
    gold = client.get("/admin/v1/gold").json()
    assert gold["status"] == "failed"
    assert "derived refresh exploded" in gold["error"]
    # And the in-flight build guard was released so a retry is not blocked.
    assert not build_routes._ACTIVE_BUILDS


def test_promote_rejects_duplicate_while_in_flight(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """In-process build lock rejects concurrent promote even before promote() writes its manifest."""
    from fastapi import BackgroundTasks

    monkeypatch.setattr(settings, "gold_database_url", f"sqlite:///{tmp_path / 'gold.db'}")
    monkeypatch.setattr(BackgroundTasks, "add_task", lambda self, func, *a, **kw: None)
    try:
        assert client.post("/admin/v1/promote").status_code == 202
        assert client.post("/admin/v1/promote").status_code == 409
    finally:
        build_routes._ACTIVE_BUILDS.clear()
