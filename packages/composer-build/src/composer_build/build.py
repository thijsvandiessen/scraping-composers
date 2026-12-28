"""Run a build into a target's staging area and swap the result in."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import Field, asdict
from pathlib import Path
from typing import Any, ClassVar, Protocol, TypeVar

from sqlalchemy import Engine, make_url

from .manifest import BuildManifest
from .phases import Phases
from .postgres import PostgresSchemaTarget
from .sqlite import SqliteFileTarget
from .target import BuildTarget

log = logging.getLogger(__name__)


class _StatsDataclass(Protocol):
    """Any dataclass instance — ``run_build`` manifests its fields via ``asdict``."""

    __dataclass_fields__: ClassVar[dict[str, Field[Any]]]


StatsT = TypeVar("StatsT", bound=_StatsDataclass)


def build_target(database_url: str, schema: str) -> BuildTarget:
    """The swap target for the database at ``database_url``.

    A SQLite file gets an atomic file replace; Postgres gets an atomic rename
    of ``schema``. Raises ``ValueError`` for a URL neither can handle — an
    in-memory SQLite database has no file to swap, and no other dialect is
    supported.
    """
    url = make_url(database_url)
    backend = url.get_backend_name()
    if backend == "postgresql":
        return PostgresSchemaTarget(url, schema)
    if backend == "sqlite" and url.database and url.database != ":memory:":
        return SqliteFileTarget(Path(url.database))
    raise ValueError(f"a build needs a sqlite file or a Postgres URL, got {database_url!r}")


def run_build(target: BuildTarget, build: Callable[[Engine], StatsT], phases: Phases | None = None) -> StatsT:
    """Run ``build`` into ``target``'s staging area and swap the result in.

    ``build`` receives an engine on the staging database and returns a stats
    dataclass; its ``asdict`` lands in the completed manifest. ``phases`` is
    the timer ``build`` records its phases in; the swap is timed as ``swap``,
    and whatever it holds lands in the manifest, failed or completed. On
    failure the staging area is discarded, the manifest records the error, the
    live database stays untouched, and the exception propagates.
    """
    phases = phases if phases is not None else Phases()
    manifest = BuildManifest.start()
    target.write_manifest(manifest)
    engine = target.begin()
    try:
        stats = build(engine)
        with phases.phase("swap"):
            target.commit()
    # BaseException, not Exception: a Ctrl-C during an hour-long rebuild must
    # still drop the staging area rather than orphan a half-built database.
    except BaseException as exc:
        target.abort()
        target.write_manifest(manifest.failed(f"{type(exc).__name__}: {exc}", phases.seconds))
        raise
    target.write_manifest(manifest.completed(asdict(stats), phases.seconds))
    log.info("built %s: %s", target.describe(), stats)
    return stats
