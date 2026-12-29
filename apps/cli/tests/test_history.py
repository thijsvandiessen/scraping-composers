"""The pipeline history: which commands append a line, what it holds, and
``composer-ingest history`` reading it back."""

import argparse
import json
import logging
from pathlib import Path
from typing import Any

import pytest
from composer_build import BuildManifest, write_build_manifest
from composer_cli.history import cmd_history, read_history, run_recorded
from composer_config import settings


def _history() -> list[dict[str, Any]]:
    return list(read_history(Path(settings.pipeline_log_path)))


def _args(command: str, result: int = 0, **kwargs: Any) -> argparse.Namespace:
    def func(_args: argparse.Namespace) -> int:
        return result

    return argparse.Namespace(command=command, func=func, **kwargs)


def test_a_pipeline_command_appends_a_line() -> None:
    assert run_recorded(_args("fetch", source="rco")) == 0
    assert run_recorded(_args("load", result=1, source="rco")) == 1

    first, second = _history()
    assert first["command"] == "fetch"
    assert first["source"] == "rco"
    assert first["status"] == "completed"
    assert first["exit_code"] == 0
    assert first["seconds"] >= 0
    assert first["started_at"] <= first["finished_at"]
    assert (second["command"], second["status"], second["exit_code"]) == ("load", "failed", 1)


def test_a_query_is_not_recorded() -> None:
    assert run_recorded(_args("stats")) == 0
    assert _history() == []


def test_the_old_name_is_recorded_as_load() -> None:
    run_recorded(_args("process", source="rco"))
    assert [e["command"] for e in _history()] == ["load"]


def test_a_command_that_raises_is_recorded_as_failed() -> None:
    def boom(_args: argparse.Namespace) -> int:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        run_recorded(argparse.Namespace(command="fetch", func=boom, source="rco"))

    (entry,) = _history()
    assert (entry["status"], entry["exit_code"]) == ("failed", None)


def test_a_ctrl_c_is_recorded_as_interrupted(tmp_path: Path) -> None:
    def interrupted(_args: argparse.Namespace) -> int:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run_recorded(
            argparse.Namespace(
                command="rebuild-silver", func=interrupted, database_url=f"sqlite:///{tmp_path / 'silver.db'}"
            )
        )

    assert _history()[0]["status"] == "interrupted"


def test_a_build_line_carries_its_manifests_stats_and_phases(tmp_path: Path) -> None:
    gold_path = tmp_path / "gold.db"
    manifest = BuildManifest.start().completed({"works": 3}, {"select_persons": 1.5, "swap": 0.1})
    write_build_manifest(gold_path, manifest)

    run_recorded(_args("promote", gold_url=f"sqlite:///{gold_path}"))

    (entry,) = _history()
    assert entry["stats"] == {"works": 3}
    assert entry["phases"] == {"select_persons": 1.5, "swap": 0.1}


def test_rebuild_silver_reads_the_silver_manifest(tmp_path: Path) -> None:
    silver_path = tmp_path / "silver.db"
    write_build_manifest(silver_path, BuildManifest.start().completed({}, {"load.rco": 2.0}))

    run_recorded(_args("rebuild-silver", database_url=f"sqlite:///{silver_path}"))

    assert _history()[0]["phases"] == {"load.rco": 2.0}


def test_an_empty_path_switches_the_history_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "pipeline_log_path", "")
    assert run_recorded(_args("fetch", source="rco")) == 0


def test_a_history_that_cannot_be_written_never_fails_the_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    blocker = tmp_path / "a-file"
    blocker.write_text("")
    monkeypatch.setattr(settings, "pipeline_log_path", str(blocker / "pipeline-runs.ndjson"))

    with caplog.at_level(logging.WARNING):
        assert run_recorded(_args("fetch", source="rco")) == 0
    assert "could not record fetch" in caplog.text


def test_read_history_skips_a_line_that_is_not_json(tmp_path: Path) -> None:
    path = tmp_path / "history.ndjson"
    path.write_text('{"command": "fetch"}\nnot json\n{"command": "load"}\n')
    assert [e["command"] for e in read_history(path)] == ["fetch", "load"]
    assert list(read_history(tmp_path / "missing.ndjson")) == []


def _history_args(**kwargs: Any) -> argparse.Namespace:
    return argparse.Namespace(**{"step": None, "source": None, "limit": 20, "phases": 5, **kwargs})


def _write(*entries: dict[str, Any]) -> None:
    with Path(settings.pipeline_log_path).open("a", encoding="utf-8") as fh:
        for entry in entries:
            fh.write(json.dumps(entry) + "\n")


def test_cmd_history_lists_entries_and_the_slowest_phases(capsys: pytest.CaptureFixture[str]) -> None:
    _write(
        {
            "command": "fetch",
            "source": "henle",
            "started_at": "2026-12-01T10:00:00+00:00",
            "status": "completed",
            "seconds": 75,
        },
        {
            "command": "promote",
            "started_at": "2026-12-01T11:00:00+00:00",
            "status": "completed",
            "seconds": 3725,
            "phases": {"swap": 0.2, "copy.works": 40.0, "select_persons": 90.0},
        },
    )

    assert cmd_history(_history_args(phases=2)) == 0

    out = capsys.readouterr().out
    assert "2026-12-01 10:00:00  fetch" in out
    assert "henle" in out
    assert "1m15s" in out
    assert "1h02m" in out
    # the two slowest phases, slowest first; the swap is left out
    assert out.index("select_persons") < out.index("copy.works")
    assert "swap" not in out


def test_cmd_history_filters_by_step_and_source(capsys: pytest.CaptureFixture[str]) -> None:
    _write(
        {
            "command": "load",
            "source": "rco",
            "started_at": "2026-12-01T10:00:00",
            "status": "completed",
            "seconds": 1,
        },
        {
            "command": "load",
            "source": "imslp",
            "started_at": "2026-12-01T10:05:00",
            "status": "failed",
            "seconds": 2,
        },
        {
            "command": "fetch",
            "source": "rco",
            "started_at": "2026-12-01T10:10:00",
            "status": "completed",
            "seconds": 3,
        },
    )

    cmd_history(_history_args(step="process", source="rco"))  # the old name finds load lines

    lines = capsys.readouterr().out.splitlines()[1:]
    assert len(lines) == 1
    assert "load" in lines[0] and "rco" in lines[0]


def test_cmd_history_says_when_there_is_none(capsys: pytest.CaptureFixture[str]) -> None:
    assert cmd_history(_history_args()) == 0
    assert "no pipeline history in" in capsys.readouterr().out
