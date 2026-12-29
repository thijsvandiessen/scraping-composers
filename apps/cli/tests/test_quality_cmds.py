"""``composer-ingest quality``: the report is recorded, and a later run that
finds more of a defect fails unless it is accepted."""

import argparse
from pathlib import Path

import pytest
from composer_cli.history import read_history, run_recorded
from composer_cli.quality_cmds import cmd_quality, last_baseline
from composer_config import settings
from composer_models.db import get_engine, init_db
from composer_warehouse.testing import FakeSource, ingest_source, person


def _quality(db_url: str, *, accept: bool = False) -> int:
    return run_recorded(
        argparse.Namespace(command="quality", func=cmd_quality, database_url=db_url, accept=accept)
    )


def _add(db_url: str, *labels: str) -> None:
    with init_db(get_engine(db_url))() as session:
        ingest_source(session, FakeSource(tuple(person(label) for label in labels), name=labels[0]))


def test_a_run_that_finds_more_fails_until_accepted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_url = f"sqlite:///{tmp_path / 'silver.db'}"
    _add(db_url, "Johann Sebastian Bach")

    assert _quality(db_url) == 0
    assert "this one is the baseline" in capsys.readouterr().out

    _add(db_url, "[Senfl, Ludwig](http://x)", "Bach [the organist], Johann Christoph")
    assert _quality(db_url) == 1
    out = capsys.readouterr().out
    assert "labels.person_markup" in out and "WORSE" in out

    # the failed run is no baseline: the next one still fails, until accepted
    assert _quality(db_url) == 1
    assert _quality(db_url, accept=True) == 0
    assert _quality(db_url) == 0

    entries = [e for e in read_history(Path(settings.pipeline_log_path)) if e["command"] == "quality"]
    assert [e["status"] for e in entries] == ["completed", "failed", "failed", "completed", "completed"]
    assert last_baseline(Path(settings.pipeline_log_path))["labels.person_markup"] == 1
