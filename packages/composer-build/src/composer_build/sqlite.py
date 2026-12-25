"""The SQLite target: a file replace."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine.interfaces import DBAPIConnection

from .manifest import BuildManifest, read_build_manifest, write_build_manifest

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
