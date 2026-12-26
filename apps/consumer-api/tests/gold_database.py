"""The gold database a test promotes into and reads back: a SQLite file, or Postgres."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest
from composer_build import BuildTarget, build_target
from composer_models.db import get_engine
from composer_models.testing import PostgresTestDatabase
from sqlalchemy import Engine


@dataclass(frozen=True)
class GoldDatabase:
    url: str
    schema: str = "gold"

    def target(self) -> BuildTarget:
        return build_target(self.url, self.schema)

    def engine(self) -> Engine:
        """An engine reading gold the way ``gold_app`` does; dispose it before the schema is dropped."""
        return get_engine(self.url, schema=self.schema, follow_swap=True)


def sqlite_gold(tmp_path: Path) -> GoldDatabase:
    return GoldDatabase(f"sqlite:///{tmp_path / 'gold.db'}")


def postgres_gold(request: pytest.FixtureRequest) -> GoldDatabase:
    """This test's own gold schema; only the Postgres variants ask for the server."""
    database: PostgresTestDatabase = request.getfixturevalue("pg_database")
    return GoldDatabase(database.url, database.gold_schema)
