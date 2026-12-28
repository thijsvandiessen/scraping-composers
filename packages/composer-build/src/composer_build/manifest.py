"""What a build reports about itself: its status, stats and phase timings.

The file helpers put it beside a SQLite database; the Postgres target keeps it
in a table (see :mod:`composer_build.postgres`).
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path


@dataclass(frozen=True)
class BuildManifest:
    status: str  # running | completed | failed
    started_at: str
    finished_at: str | None = None
    error: str | None = None
    stats: dict[str, int] = field(default_factory=dict[str, int])
    #: Seconds per phase (see :class:`~composer_build.phases.Phases`); a caller's phases that ran before
    #: the build itself (promote's ``refresh_derived``) are included, so they can
    #: add up to more than ``finished_at - started_at``.
    phases: dict[str, float] = field(default_factory=dict[str, float])

    @classmethod
    def start(cls) -> BuildManifest:
        return cls(status="running", started_at=datetime.now(UTC).isoformat())

    def completed(self, stats: dict[str, int], phases: dict[str, float] | None = None) -> BuildManifest:
        return replace(
            self,
            status="completed",
            finished_at=datetime.now(UTC).isoformat(),
            stats=stats,
            phases=dict(phases or {}),
        )

    def failed(self, error: str, phases: dict[str, float] | None = None) -> BuildManifest:
        return replace(
            self,
            status="failed",
            finished_at=datetime.now(UTC).isoformat(),
            error=error,
            phases=dict(phases or {}),
        )


def manifest_path(db_path: str | Path) -> Path:
    return Path(f"{db_path}.manifest.json")


def write_build_manifest(db_path: str | Path, manifest: BuildManifest) -> None:
    path = manifest_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(manifest), ensure_ascii=False), encoding="utf-8")


def read_build_manifest(db_path: str | Path) -> BuildManifest | None:
    path = manifest_path(db_path)
    if not path.exists():
        return None
    return BuildManifest(**json.loads(path.read_text(encoding="utf-8")))
