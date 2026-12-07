"""The pipeline history: one line per pipeline command, appended to a file.

Every step already records its latest outcome somewhere (a fetch in its bucket
manifest, a load in ``ingest_runs``, a rebuild or promote in its build
manifest), but a rebuild replaces silver and both build manifests are
overwritten by the next build. So nothing could say whether promote got slower
over a month, or which rebuild phase did. This file can: it lives outside every
database (``PIPELINE_LOG_PATH``, default ``./pipeline-runs.ndjson``) and is
only ever appended to.

Each line records the command, its source where it has one, when it started
and finished, how many seconds it took, its exit code and status. A
``rebuild-silver`` or ``promote`` line also carries its build manifest's stats
and per-phase seconds, and a ``quality`` line its measurements, which the next
``quality`` run compares itself with. Recording never fails a command: a history that cannot
be written is logged and skipped. An empty ``PIPELINE_LOG_PATH`` switches it off.
"""

from __future__ import annotations

import argparse
import json
import logging
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from composer_config import settings
from composer_gold import gold_target
from composer_warehouse.build import BuildManifest
from composer_warehouse.rebuild import silver_target

log = logging.getLogger(__name__)

#: The commands that move or build data; queries are not recorded.
PIPELINE_COMMANDS = frozenset(
    {
        "fetch",
        "load",
        "compact",
        "rebuild-silver",
        "dedupe-persons",
        "anchor-ensembles",
        "derive-concerts",
        "derive-recordings",
        "link-genres",
        "promote",
        "export-neo4j",
        "quality",
        "snapshot-connections",
    }
)

#: Old command names, recorded under the current one.
_ALIASES = {"process": "load"}


def _command(args: argparse.Namespace) -> str:
    name: str = args.command
    return _ALIASES.get(name, name)


def _build_manifest(command: str, args: argparse.Namespace) -> BuildManifest | None:
    if command == "rebuild-silver":
        return silver_target(args.database_url).read_manifest()
    if command == "promote":
        return gold_target(args.gold_url).read_manifest()
    return None


def _details(command: str, args: argparse.Namespace) -> dict[str, Any]:
    """The source a command ran for, and a build's stats and phases."""
    details: dict[str, Any] = {}
    source = getattr(args, "source", None)
    if source is not None:
        details["source"] = source
    manifest = _build_manifest(command, args)
    if manifest is not None:
        details["stats"] = manifest.stats
        details["phases"] = manifest.phases
    # A command can leave more to record on its arguments (quality its counts).
    details.update(getattr(args, "history_details", None) or {})
    return details


def _append(path: Path, entry: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def run_recorded(args: argparse.Namespace) -> int:
    """Run the parsed command, appending a history line if it is a pipeline step."""
    command = _command(args)
    if command not in PIPELINE_COMMANDS or not settings.pipeline_log_path:
        return args.func(args)
    started = datetime.now(UTC)
    clock = time.perf_counter()
    code: int | None = None
    status = "failed"
    try:
        result: int = args.func(args)
        code = result
        status = "completed" if result == 0 else "failed"
        return result
    except KeyboardInterrupt:
        status = "interrupted"
        raise
    finally:
        try:
            entry: dict[str, Any] = {
                "command": command,
                "started_at": started.isoformat(),
                "finished_at": datetime.now(UTC).isoformat(),
                "seconds": round(time.perf_counter() - clock, 3),
                "exit_code": code,
                "status": status,
                **_details(command, args),
            }
            _append(Path(settings.pipeline_log_path), entry)
        except Exception:
            log.warning("could not record %s in the pipeline history", command, exc_info=True)


def read_history(path: Path) -> Iterator[dict[str, Any]]:
    """Every recorded line, oldest first; a line that isn't JSON is skipped."""
    if not path.exists():
        return
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue


def _duration(seconds: float) -> str:
    minutes, secs = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h{minutes:02d}m"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{seconds:.1f}s"


def cmd_history(args: argparse.Namespace) -> int:
    path = Path(settings.pipeline_log_path)
    entries = [
        e
        for e in read_history(path)
        if (args.step is None or e.get("command") == _ALIASES.get(args.step, args.step))
        and (args.source is None or e.get("source") == args.source)
    ][-args.limit :]
    if not entries:
        print(f"no pipeline history in {path}")
        return 0
    print(f"{'started (UTC)':<20} {'command':<20} {'source':<22} {'status':<11} {'took':>8}")
    for entry in entries:
        started = str(entry.get("started_at", ""))[:19].replace("T", " ")
        print(
            f"{started:<20} {entry.get('command', ''):<20} {entry.get('source') or '':<22}"
            f" {entry.get('status', ''):<11} {_duration(float(entry.get('seconds', 0))):>8}"
        )
        phases: dict[str, float] = entry.get("phases") or {}
        if args.phases and phases:
            for name, seconds in sorted(phases.items(), key=lambda item: -item[1])[: args.phases]:
                print(f"{'':<20}   {name:<40} {_duration(seconds):>8}")
    return 0
