"""Engine/session setup for the silver database.

Takes a SQLite file or a ``postgresql+psycopg://user:pass@host:5432/composers``
URL (install with the ``postgres`` extra). Which database that is comes from
the caller: the apps read it from the settings, this package never does.
"""

from __future__ import annotations

import re

from sqlalchemy import Connection, Engine, create_engine, make_url, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from . import Base

# Schema names cannot be bound parameters, so anything that reaches DDL has to
# be validated rather than escaped.
_SCHEMA_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,50}$")
# Table and column names reach SQL as text too, for the same reason.
_IDENTIFIER = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def get_engine(url: str, *, schema: str | None = None, follow_swap: bool = False) -> Engine:
    """Engine for ``url``.

    On Postgres ``schema`` is required (SQLite has none and ignores it): the
    connection is pinned to it through libpq's ``-csearch_path``, so
    unqualified DDL and ORM statements can only ever touch that schema. That is
    what lets ``rebuild-silver`` build into a staging schema with the same
    models and the same code: the pin is enforced server-side, so nothing
    compiled can escape it, and a missing schema fails loudly instead of
    silently writing to the live one.

    Pass ``follow_swap=True`` for long-lived readers: on SQLite that disables
    connection pooling (``NullPool``) so atomic file swaps are seen on the next
    query instead of serving a stale inode; on Postgres schema names resolve per
    statement so pooled connections already follow the swap.
    """
    resolved = make_url(url)
    if resolved.get_backend_name() != "postgresql":
        if follow_swap and resolved.get_backend_name() == "sqlite":
            return create_engine(resolved, poolclass=NullPool)
        return create_engine(resolved)
    if schema is None:
        raise ValueError("a Postgres engine needs the schema to pin its connections to")
    if not _SCHEMA_NAME.match(schema):
        raise ValueError(f"invalid schema name {schema!r}")
    return create_engine(
        resolved,
        connect_args={"options": f"-csearch_path={schema}"},
        # A rebuild renames schemas under live readers; pre-ping so a pooled
        # connection that was broken meanwhile is replaced rather than raised.
        pool_pre_ping=True,
        pool_recycle=300,
    )


def pinned_schema(session: Session) -> str:
    """The Postgres schema :func:`get_engine` pinned the session's connections to.

    Asked of the connection rather than of ``current_schema()``, which is NULL
    while the schema does not exist yet.
    """
    return session.execute(text("SELECT current_setting('search_path')")).scalar_one()


def init_db(engine: Engine) -> sessionmaker[Session]:
    """Session factory for ``engine``, creating the schema on SQLite.

    On SQLite the schema is created on demand: silver is disposable there, and
    a schema change means replaying bronze rather than migrating. On Postgres
    the schema belongs to Alembic (``alembic upgrade head``) or to
    ``rebuild-silver``'s staging build, both of which stamp what they create —
    so creating tables here would leave an unstamped schema that no migration
    could ever run against.
    """
    if engine.dialect.name == "sqlite":
        Base.metadata.create_all(engine)
    return sessionmaker(engine, expire_on_commit=False)


def resync_pk_sequence(session: Session | Connection, table: str, column: str = "id") -> None:
    """Move a serial primary key's sequence past the largest id in the table.

    Bulk inserts that assign integer ids explicitly (the gold promote copies
    silver's ids) bypass the sequence, which on Postgres stays
    at 1 — so the next ORM insert collides on the primary key. SQLite has no
    sequences and no such problem, so this is a no-op there.
    """
    bind = session if isinstance(session, Connection) else session.bind
    if bind is None or bind.dialect.name != "postgresql":
        return
    if not _IDENTIFIER.match(table) or not _IDENTIFIER.match(column):
        raise ValueError(f"invalid table or column name: {table!r}.{column!r}")
    session.execute(
        text(
            "SELECT setval(pg_get_serial_sequence(:table, :column),"  # noqa: S608 - validated by _IDENTIFIER
            f" coalesce((SELECT max({column}) FROM {table}), 0) + 1, false)"
        ),
        {"table": table, "column": column},
    )
