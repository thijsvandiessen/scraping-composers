"""Atomic database builds with a status manifest.

A build writes a fresh database into a staging area no reader can see, then
swaps it in indivisibly, so readers never see a half-built result. Progress and
outcome land in a manifest — a crashed build can never be mistaken for a
completed one — along with how long each named phase of the build took
(:class:`Phases`), so a slow build shows where its time went. Both the gold
promote step and the silver rebuild use this machinery.

Where the staging area lives and what "swap" means depends on the backend, so
``run_build`` talks to a :class:`BuildTarget` rather than to a filesystem path.
:class:`SqliteFileTarget` builds into ``{db_path}.tmp`` and swaps with
:func:`os.replace`; the Postgres target (see :mod:`composer_warehouse.postgres`)
builds into a staging schema and swaps with ``ALTER SCHEMA … RENAME``. Both are
atomic; neither can leave a partially applied result behind.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import Field, asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar, Protocol, TypeVar

from sqlalchemy import Engine, create_engine, event, make_url
from sqlalchemy.engine.interfaces import DBAPIConnection

log = logging.getLogger(__name__)


class _StatsDataclass(Protocol):
    """Any dataclass instance — ``run_build`` manifests its fields via ``asdict``."""

    __dataclass_fields__: ClassVar[dict[str, Field[Any]]]


StatsT = TypeVar("StatsT", bound=_StatsDataclass)


@dataclass
class Phases:
    """Wall-clock seconds per named phase of a build, in the order they started.

    A phase that raises is timed too, so a failed build's manifest shows how far
    it got and how long the phase it died in ran. A name used twice adds up.
    """

    seconds: dict[str, float] = field(default_factory=dict[str, float])

    @contextmanager
    def phase(self, name: str) -> Generator[None]:
        started = time.perf_counter()
        try:
            yield
        finally:
            elapsed = time.perf_counter() - started
            self.seconds[name] = round(self.seconds.get(name, 0.0) + elapsed, 3)


@contextmanager
def timed(phases: Phases | None, name: str) -> Generator[None]:
    """:meth:`Phases.phase` when timing is wanted, a no-op otherwise."""
    if phases is None:
        yield
    else:
        with phases.phase(name):
            yield


@dataclass(frozen=True)
class BuildManifest:
    status: str  # running | completed | failed
    started_at: str
    finished_at: str | None = None
    error: str | None = None
    stats: dict[str, int] = field(default_factory=dict[str, int])
    #: Seconds per phase (see :class:`Phases`); a caller's phases that ran before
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


class BuildTarget(Protocol):
    """Where a build lands, and how the finished result is swapped in.

    ``begin`` returns an engine on a staging area no reader can see; ``commit``
    makes it the live database in one indivisible step; ``abort`` throws it
    away. The manifest lives outside whatever ``commit`` replaces, so it
    survives the build it is describing.
    """

    def describe(self) -> str:
        """The live database, for logs and error messages."""
        ...

    def backend(self) -> str:
        """``sqlite`` or ``postgres`` — how the swap is performed."""
        ...

    def exists(self) -> bool:
        """Whether a built silver database is actually there to read."""
        ...

    def read_manifest(self) -> BuildManifest | None: ...

    def write_manifest(self, manifest: BuildManifest) -> None: ...

    def begin(self) -> Engine:
        """Create the staging area and return an engine bound to it."""
        ...

    def commit(self) -> None:
        """Atomically replace the live database with the staged one."""
        ...

    def abort(self) -> None:
        """Discard the staging area, leaving the live database untouched."""
        ...


#: How a staging file is written. Nobody reads it before the swap and a crashed
#: build is thrown away, so it needs no protection against power loss while it
#: is being built; :meth:`SqliteFileTarget.commit` syncs the finished file once.
#: The cache (in KiB) keeps the random-order UUID indexes of a multi-GB build in
#: memory instead of re-reading their pages.
_STAGING_PRAGMAS = ("synchronous = OFF", "journal_mode = MEMORY", "cache_size = -512000")


def _use_staging_pragmas(connection: DBAPIConnection, _record: object) -> None:
    cursor = connection.cursor()
    for pragma in _STAGING_PRAGMAS:
        cursor.execute(f"PRAGMA {pragma}")
    cursor.close()


def _sync_to_disk(path: Path) -> None:
    with path.open("rb+") as file:
        os.fsync(file.fileno())


@dataclass
class SqliteFileTarget:
    """A SQLite file swapped in with :func:`os.replace`."""

    path: Path
    _tmp: Path = field(init=False)
    _engine: Engine | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        self._tmp = Path(f"{self.path}.tmp")

    def describe(self) -> str:
        return str(self.path)

    def backend(self) -> str:
        return "sqlite"

    def exists(self) -> bool:
        return self.path.exists()

    def read_manifest(self) -> BuildManifest | None:
        return read_build_manifest(self.path)

    def write_manifest(self, manifest: BuildManifest) -> None:
        write_build_manifest(self.path, manifest)

    def begin(self) -> Engine:
        self._tmp.unlink(missing_ok=True)
        self._engine = create_engine(f"sqlite:///{self._tmp}")
        event.listen(self._engine, "connect", _use_staging_pragmas)
        return self._engine

    def commit(self) -> None:
        self._dispose()
        _sync_to_disk(self._tmp)
        os.replace(self._tmp, self.path)

    def abort(self) -> None:
        self._dispose()
        self._tmp.unlink(missing_ok=True)

    def _dispose(self) -> None:
        # Release the file handle before moving or deleting the file it points
        # at; on Windows an open handle would block both.
        if self._engine is not None:
            self._engine.dispose()
            self._engine = None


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
        from .postgres import PostgresSchemaTarget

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
