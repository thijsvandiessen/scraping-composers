"""The interface a build writes through, whatever the backend."""

from __future__ import annotations

from typing import Protocol

from sqlalchemy import Engine

from .manifest import BuildManifest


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
        """Whether a built database is actually there to read."""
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
