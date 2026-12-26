"""``composer-ingest quality``: the silver quality report, gated on the last one.

Each run measures every check in :mod:`composer_warehouse.quality` and
compares it with the last ``quality`` run that passed, which the pipeline
history keeps. A gated check that got worse fails the command, so running it
after a load catches the load that let new mess in. A run that passes becomes
the next one's baseline, so a fix tightens the gate by itself. ``--accept``
records a run as passing whatever it finds: for a change that is meant to move
a number, such as a new source with more unmatched mentions.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from composer_config import settings
from composer_models.db import init_db
from composer_warehouse.quality import Finding, measure, regressions

from .from_settings import silver_engine
from .history import read_history

COMMAND = "quality"


def last_baseline(path: Path) -> dict[str, float]:
    """The measurements of the last ``quality`` run that passed, or none."""
    baseline: dict[str, float] = {}
    for entry in read_history(path):
        if entry.get("command") == COMMAND and entry.get("status") == "completed" and "quality" in entry:
            baseline = entry["quality"]
    return baseline


def _number(value: float) -> str:
    """A share (a float) as a percentage, a count (an int) with separators."""
    return f"{value:.2%}" if isinstance(value, float) else f"{value:,}"


def _print(findings: list[Finding], baseline: dict[str, float], worse: set[str]) -> None:
    print(f"{'check':<52} {'now':>10} {'before':>10}")
    for finding in findings:
        before = baseline.get(finding.name)
        mark = "  WORSE" if finding.name in worse else "" if finding.gated else "  (not gated)"
        print(
            f"{finding.name:<52} {_number(finding.value):>10}"
            f" {_number(before) if before is not None else '-':>10}{mark}"
        )


def cmd_quality(args: argparse.Namespace) -> int:
    session_factory = init_db(silver_engine(args.database_url))
    with session_factory() as session:
        findings = measure(session)
    baseline = last_baseline(Path(settings.pipeline_log_path)) if settings.pipeline_log_path else {}
    worse = regressions(findings, baseline)
    _print(findings, baseline, {finding.name for finding in worse})
    # The pipeline history records these, and the next run reads them back.
    args.history_details = {"quality": {finding.name: finding.value for finding in findings}}
    if not baseline:
        print("\nno earlier quality run to compare with: this one is the baseline")
    if worse and not args.accept:
        print(f"\n{len(worse)} check(s) got worse; fix the cause, or re-run with --accept if it is meant")
        return 1
    return 0
