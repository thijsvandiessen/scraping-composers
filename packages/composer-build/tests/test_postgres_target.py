"""The Postgres schema swap: the atomic-rename analogue of the file replace."""

from __future__ import annotations

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import pytest
from composer_build import BuildTarget, Phases, build_target, postgres, run_build, schema_read_lock
from composer_models.db import get_engine
from composer_models.testing import PostgresTestDatabase, requires_postgres
from composer_models.testing import pg_database as pg_database
from sqlalchemy import Engine, make_url, text

pytestmark = requires_postgres


@dataclass(frozen=True)
class _Stats:
    rows: int = 0


def _silver(database: PostgresTestDatabase) -> BuildTarget:
    """The swap target ``rebuild-silver`` uses."""
    return build_target(database.url, database.silver_schema)


def _write(engine: Engine, value: str) -> None:
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE marker (value TEXT)"))
        conn.execute(text("INSERT INTO marker (value) VALUES (:value)"), {"value": value})


def _live_marker(database: PostgresTestDatabase) -> str | None:
    engine = get_engine(database.url, schema=database.silver_schema)
    try:
        with engine.connect() as conn:
            return conn.scalar(text("SELECT value FROM marker"))
    finally:
        engine.dispose()


def _schemas_like(url: str, pattern: str) -> list[str]:
    engine = get_engine(url, schema="public")
    try:
        with engine.connect() as conn:
            return list(
                conn.scalars(
                    text("SELECT nspname FROM pg_namespace WHERE nspname LIKE :pattern"),
                    {"pattern": pattern},
                )
            )
    finally:
        engine.dispose()


def _build_writing(value: str):
    def build(engine: Engine) -> _Stats:
        _write(engine, value)
        return _Stats(rows=1)

    return build


def test_first_build_on_an_empty_database(pg_database: PostgresTestDatabase) -> None:
    # Nothing to demote yet: commit() must not try to rename a schema that
    # isn't there.
    stats = run_build(_silver(pg_database), _build_writing("first"))

    assert stats == _Stats(rows=1)
    assert _live_marker(pg_database) == "first"


def test_swap_replaces_the_live_schema(pg_database: PostgresTestDatabase) -> None:
    run_build(_silver(pg_database), _build_writing("old"))
    run_build(_silver(pg_database), _build_writing("new"))

    assert _live_marker(pg_database) == "new"
    # The demoted copy is cleaned up rather than accumulating.
    assert _schemas_like(pg_database.url, f"{pg_database.silver_schema}\\_old") == []


def test_failed_build_leaves_the_live_schema_untouched(pg_database: PostgresTestDatabase) -> None:
    run_build(_silver(pg_database), _build_writing("good"))

    def failing(engine: Engine) -> _Stats:
        _write(engine, "half-built")
        raise RuntimeError("boom")

    target = _silver(pg_database)
    with pytest.raises(RuntimeError, match="boom"):
        run_build(target, failing)

    assert _live_marker(pg_database) == "good"
    manifest = target.read_manifest()
    assert manifest is not None
    assert manifest.status == "failed"
    assert manifest.error == "RuntimeError: boom"
    # And no staging schema is orphaned behind it.
    assert _schemas_like(pg_database.url, f"{pg_database.silver_schema}\\_build\\_%") == []


def test_readers_survive_the_swap(pg_database: PostgresTestDatabase) -> None:
    """A pooled reader sees the new data after a rebuild, without a restart.

    Name resolution happens per statement and Postgres invalidates the cached
    plans a rename affects, so a connection that predates the swap follows it —
    including one whose statements psycopg has prepared server-side (verified
    both with and without auto-prepare). This is the property the ``NullPool``
    branch in consumer-api provides for SQLite, where the swap replaces the
    file under an already-open handle; Postgres needs no such workaround.
    """
    run_build(_silver(pg_database), _build_writing("before"))

    reader = get_engine(pg_database.url, schema=pg_database.silver_schema)
    try:
        with reader.connect() as conn:
            # Well past psycopg's auto-prepare threshold, so the reader is
            # in the state most likely to have cached a stale plan.
            for _ in range(10):
                assert conn.scalar(text("SELECT value FROM marker")) == "before"

            run_build(_silver(pg_database), _build_writing("after"))

            conn.rollback()  # end the snapshot the reader has been holding
            assert conn.scalar(text("SELECT value FROM marker")) == "after"
    finally:
        reader.dispose()


def test_manifest_survives_the_schema_it_describes(pg_database: PostgresTestDatabase) -> None:
    # The manifest lives in composer_meta, outside everything the swap touches,
    # so it cannot be destroyed by the build it is recording.
    run_build(_silver(pg_database), _build_writing("one"))
    run_build(_silver(pg_database), _build_writing("two"))

    manifest = _silver(pg_database).read_manifest()
    assert manifest is not None
    assert manifest.status == "completed"
    assert manifest.stats == {"rows": 1}
    assert manifest.finished_at is not None


def test_builds_starting_together_on_a_fresh_server_share_one_manifest_table(
    pg_database: PostgresTestDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    # CREATE SCHEMA IF NOT EXISTS races itself: without a lock, the second of
    # two builds starting at once on a fresh server fails on a duplicate key.
    # A schema of its own stands in for composer_meta, which other tests made.
    meta = f"meta_{uuid.uuid4().hex[:10]}"
    monkeypatch.setattr(postgres, "_META_SCHEMA", meta)
    workers = 8
    start = threading.Barrier(workers)

    def read() -> None:
        target = _silver(pg_database)
        start.wait()
        assert target.read_manifest() is None

    try:
        with ThreadPoolExecutor(workers) as pool:
            for future in [pool.submit(read) for _ in range(workers)]:
                future.result()
    finally:
        engine = get_engine(pg_database.url, schema="public")
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{meta}" CASCADE'))
        engine.dispose()


def test_concurrent_rebuild_is_rejected(pg_database: PostgresTestDatabase) -> None:
    first = _silver(pg_database)
    first.begin()
    try:
        with pytest.raises(RuntimeError, match="already in progress"):
            _silver(pg_database).begin()
    finally:
        first.abort()

    # Once the first build releases the lock, a new one can start.
    second = _silver(pg_database)
    second.begin()
    second.abort()


def test_a_reader_lock_holds_off_a_rebuild_of_that_schema_only(pg_database: PostgresTestDatabase) -> None:
    with schema_read_lock(make_url(pg_database.url), pg_database.silver_schema):
        with pytest.raises(RuntimeError, match="already in progress"):
            _silver(pg_database).begin()
        # Locks are per schema: gold on the same server builds regardless.
        other = build_target(pg_database.url, pg_database.gold_schema)
        other.begin()
        other.abort()

    # Released with the block: the rebuild can start now.
    rebuild = _silver(pg_database)
    rebuild.begin()
    rebuild.abort()


def test_a_running_rebuild_refuses_a_reader(pg_database: PostgresTestDatabase) -> None:
    rebuild = _silver(pg_database)
    rebuild.begin()
    try:
        with pytest.raises(RuntimeError, match="being rebuilt"):
            with schema_read_lock(make_url(pg_database.url), pg_database.silver_schema):
                pass
    finally:
        rebuild.abort()


def test_exists_reports_a_built_database_not_a_bare_schema(pg_database: PostgresTestDatabase) -> None:
    target = _silver(pg_database)
    assert target.exists() is False

    run_build(_silver(pg_database), lambda engine: _Stats(rows=0))
    # The schema exists now but holds no silver tables, which is not a
    # database anyone can read.
    assert _silver(pg_database).exists() is False


def test_manifest_phases_round_trip(pg_database: PostgresTestDatabase) -> None:
    phases = Phases()

    def build(engine: Engine) -> _Stats:
        with phases.phase("write"):
            return _build_writing("timed")(engine)

    run_build(_silver(pg_database), build, phases)

    manifest = _silver(pg_database).read_manifest()
    assert manifest is not None
    assert list(manifest.phases) == ["write", "swap"]
