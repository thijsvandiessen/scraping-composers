"""Fixtures for tests that need a real Postgres.

Everything here is inert unless ``COMPOSER_TEST_POSTGRES_URL`` names a database
the test run may rewrite (``docker compose up -d postgres``). With it unset,
``requires_postgres`` skips, so the SQLite-only test matrix and a developer
without Docker both pass untouched.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from sqlalchemy import text

from .db import get_engine

POSTGRES_URL_ENV = "COMPOSER_TEST_POSTGRES_URL"


def postgres_test_url() -> str | None:
    return os.environ.get(POSTGRES_URL_ENV) or None


requires_postgres = pytest.mark.skipif(
    postgres_test_url() is None,
    reason=f"set {POSTGRES_URL_ENV} to a scratch database to run the Postgres tests",
)


def drop_test_schemas(url: str, prefix: str) -> None:
    """Drop ``prefix``, every schema named ``{prefix}_*``, and their manifests.

    The build manifest deliberately lives outside the schemas a swap replaces,
    so dropping those does not reach it — a test's row would otherwise outlive
    the test and accumulate in a shared database.
    """
    engine = get_engine(url, schema="public")
    try:
        with engine.begin() as conn:
            names = conn.scalars(
                text("SELECT nspname FROM pg_namespace WHERE nspname = :prefix OR nspname LIKE :pattern"),
                {"prefix": prefix, "pattern": f"{prefix}\\_%"},
            ).all()
            for name in names:
                conn.execute(text(f'DROP SCHEMA IF EXISTS "{name}" CASCADE'))
            if conn.scalar(text("SELECT to_regclass('composer_meta.build_manifest')")) is not None:
                conn.execute(
                    text(
                        "DELETE FROM composer_meta.build_manifest"
                        " WHERE target = :prefix OR target LIKE :pattern"
                    ),
                    {"prefix": prefix, "pattern": f"{prefix}\\_%"},
                )
    finally:
        engine.dispose()


@dataclass(frozen=True)
class PostgresTestDatabase:
    """The server under test and the schemas one test may use on it."""

    url: str
    silver_schema: str
    gold_schema: str


@pytest.fixture
def pg_database() -> Iterator[PostgresTestDatabase]:
    """A scratch Postgres with silver and gold schemas of this test's own.

    No other test shares the schemas, so tests stay isolated and can run in
    parallel against one database; they are dropped afterwards. Silver and gold
    share the server here; in real use gold has one of its own, which the code
    only ever sees as a second URL.
    """
    url = postgres_test_url()
    if url is None:  # pragma: no cover - guarded by requires_postgres
        pytest.skip(f"{POSTGRES_URL_ENV} is not set")
    schema = f"t{uuid.uuid4().hex[:10]}"
    try:
        yield PostgresTestDatabase(url, silver_schema=schema, gold_schema=f"{schema}_gold")
    finally:
        drop_test_schemas(url, schema)
