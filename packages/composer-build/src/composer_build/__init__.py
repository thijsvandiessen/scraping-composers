"""Atomic database builds with a status manifest.

A build writes a fresh database into a staging area no reader can see, then
swaps it in indivisibly, so readers never see a half-built result. Progress and
outcome land in a manifest — a crashed build can never be mistaken for a
completed one — along with how long each named phase of the build took
(:class:`~composer_build.phases.Phases`), so a slow build shows where its time went. Both the gold
promote step and the silver rebuild use this machinery.

Where the staging area lives and what "swap" means depends on the backend, so
``run_build`` talks to a :class:`~composer_build.target.BuildTarget` rather than to a filesystem path.
:class:`~composer_build.sqlite.SqliteFileTarget` builds into ``{db_path}.tmp`` and swaps with
:func:`os.replace`; the Postgres target (see :mod:`composer_build.postgres`)
builds into a staging schema and swaps with ``ALTER SCHEMA … RENAME``. Both are
atomic; neither can leave a partially applied result behind.
"""

from .build import build_target, run_build
from .manifest import BuildManifest, manifest_path, read_build_manifest, write_build_manifest
from .phases import Phases, timed
from .postgres import PostgresSchemaTarget, schema_read_lock
from .sqlite import SqliteFileTarget
from .target import BuildTarget

__all__ = [
    "BuildManifest",
    "BuildTarget",
    "Phases",
    "PostgresSchemaTarget",
    "SqliteFileTarget",
    "build_target",
    "manifest_path",
    "read_build_manifest",
    "run_build",
    "schema_read_lock",
    "timed",
    "write_build_manifest",
]
