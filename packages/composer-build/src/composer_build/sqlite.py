"""The SQLite target: a file replace."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import Engine, create_engine

from .manifest import BuildManifest, read_build_manifest, write_build_manifest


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
        return self._engine

    def commit(self) -> None:
        self._dispose()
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
