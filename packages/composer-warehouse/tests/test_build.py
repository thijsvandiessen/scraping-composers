"""Tests for the shared atomic-swap build helper."""

import os
from dataclasses import dataclass
from pathlib import Path

import pytest
from composer_warehouse.build import (
    BuildManifest,
    Phases,
    SqliteFileTarget,
    manifest_path,
    read_build_manifest,
    run_build,
    timed,
)
from sqlalchemy import Engine, text


@dataclass(frozen=True)
class _Stats:
    rows: int = 0


def _write(engine: Engine, value: str) -> None:
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE IF NOT EXISTS marker (value TEXT)"))
        conn.execute(text("INSERT INTO marker (value) VALUES (:value)"), {"value": value})


def _read(db_path: Path) -> str | None:
    from sqlalchemy import create_engine

    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as conn:
            return conn.execute(text("SELECT value FROM marker")).scalar()
    finally:
        engine.dispose()


def test_run_build_swaps_result_in_and_writes_manifest(tmp_path: Path) -> None:
    db_path = tmp_path / "out.db"

    def build(engine: Engine) -> _Stats:
        _write(engine, "built")
        return _Stats(rows=3)

    stats = run_build(SqliteFileTarget(db_path), build)

    assert stats == _Stats(rows=3)
    assert _read(db_path) == "built"
    assert not Path(f"{db_path}.tmp").exists()
    manifest = read_build_manifest(db_path)
    assert manifest is not None
    assert manifest.status == "completed"
    assert manifest.finished_at is not None
    assert manifest.stats == {"rows": 3}


def test_run_build_syncs_the_staging_file_before_the_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The staging file is built without syncs, so it must reach the disk whole
    before it replaces the live database."""
    db_path = tmp_path / "out.db"
    steps: list[str] = []
    fsync, swap = os.fsync, os.replace

    def recording_fsync(fd: int) -> None:
        steps.append("sync")
        fsync(fd)

    def recording_swap(source: Path, target: Path) -> None:
        steps.append("swap")
        swap(source, target)

    monkeypatch.setattr(os, "fsync", recording_fsync)
    monkeypatch.setattr(os, "replace", recording_swap)

    def build(engine: Engine) -> _Stats:
        with engine.connect() as conn:
            assert conn.execute(text("PRAGMA synchronous")).scalar() == 0
        _write(engine, "built")
        return _Stats(rows=1)

    run_build(SqliteFileTarget(db_path), build)

    assert steps == ["sync", "swap"]
    assert _read(db_path) == "built"


def test_run_build_failure_keeps_previous_database(tmp_path: Path) -> None:
    db_path = tmp_path / "out.db"

    def seed(engine: Engine) -> _Stats:
        _write(engine, "previous")
        return _Stats(rows=1)

    run_build(SqliteFileTarget(db_path), seed)

    def build(engine: Engine) -> _Stats:
        _write(engine, "half-built")
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        run_build(SqliteFileTarget(db_path), build)

    assert _read(db_path) == "previous"
    manifest = read_build_manifest(db_path)
    assert manifest is not None
    assert manifest.status == "failed"
    assert manifest.error == "RuntimeError: boom"


def test_run_build_failure_leaves_no_staging_file(tmp_path: Path) -> None:
    """A crashed build must not orphan a half-built database beside the real
    one — the next run would otherwise start from someone else's leftovers."""
    db_path = tmp_path / "out.db"

    def build(engine: Engine) -> _Stats:
        _write(engine, "half-built")
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        run_build(SqliteFileTarget(db_path), build)

    assert not Path(f"{db_path}.tmp").exists()


def test_run_build_discards_the_staging_area_on_keyboard_interrupt(tmp_path: Path) -> None:
    # KeyboardInterrupt is a BaseException: an interrupted hour-long rebuild
    # has to clean up just like a failed one.
    db_path = tmp_path / "out.db"

    def build(engine: Engine) -> _Stats:
        _write(engine, "half-built")
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run_build(SqliteFileTarget(db_path), build)

    assert not Path(f"{db_path}.tmp").exists()
    manifest = read_build_manifest(db_path)
    assert manifest is not None
    assert manifest.status == "failed"


def test_read_build_manifest_missing_returns_none(tmp_path: Path) -> None:
    assert read_build_manifest(tmp_path / "nowhere.db") is None


def test_phases_time_each_phase_and_add_up_a_repeated_name() -> None:
    phases = Phases()
    with phases.phase("load"):
        pass
    with phases.phase("dedupe"):
        pass
    first = phases.seconds["load"]
    with phases.phase("load"):
        pass
    assert list(phases.seconds) == ["load", "dedupe"]
    assert phases.seconds["load"] >= first >= 0


def test_a_phase_that_raises_is_timed_too() -> None:
    phases = Phases()
    with pytest.raises(RuntimeError), phases.phase("doomed"):
        raise RuntimeError("boom")
    assert "doomed" in phases.seconds


def test_timed_without_phases_does_nothing() -> None:
    with timed(None, "anything"):
        pass
    phases = Phases()
    with timed(phases, "counted"):
        pass
    assert list(phases.seconds) == ["counted"]


def test_run_build_records_the_builds_phases_and_the_swap(tmp_path: Path) -> None:
    db_path = tmp_path / "out.db"
    phases = Phases()

    def build(engine: Engine) -> _Stats:
        with phases.phase("write"):
            _write(engine, "built")
        return _Stats(rows=1)

    run_build(SqliteFileTarget(db_path), build, phases)

    manifest = read_build_manifest(db_path)
    assert manifest is not None
    assert list(manifest.phases) == ["write", "swap"]


def test_a_failed_build_keeps_the_phases_it_got_through(tmp_path: Path) -> None:
    db_path = tmp_path / "out.db"
    phases = Phases()

    def build(engine: Engine) -> _Stats:
        with phases.phase("first"):
            _write(engine, "half")
        with phases.phase("second"):
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        run_build(SqliteFileTarget(db_path), build, phases)

    manifest = read_build_manifest(db_path)
    assert manifest is not None
    assert manifest.status == "failed"
    assert list(manifest.phases) == ["first", "second"]


def test_a_manifest_written_before_phases_reads_with_none(tmp_path: Path) -> None:
    db_path = tmp_path / "out.db"
    manifest_path(db_path).write_text(
        '{"status": "completed", "started_at": "2026-11-30T18:31:29+00:00", "stats": {"rows": 1}}'
    )
    assert read_build_manifest(db_path) == BuildManifest(
        status="completed", started_at="2026-11-30T18:31:29+00:00", stats={"rows": 1}
    )
