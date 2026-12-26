"""Alembic environment for the silver schema.

This is the entry point of the ``alembic`` command, so like an app it reads the
settings: the URL is never configured in ``alembic.ini``, and ``alembic upgrade
head`` always targets whatever the application targets. A caller running
migrations in-process names its own database instead, through
:func:`composer_models.alembic_support.alembic_config`.

Note what is deliberately *absent*: ``version_table_schema``. ``get_engine``
pins ``search_path`` to the silver schema on Postgres, which makes
``current_schema()`` the silver schema — so ``alembic_version`` is created
inside it, reflection targets it, and autogenerate never writes a
``schema=`` argument into a revision. The revisions stay schema-agnostic,
which is also what lets them run unchanged against SQLite.
"""

from __future__ import annotations

from alembic import context
from composer_models import Base
from composer_models.db import get_engine
from sqlalchemy import Connection, text

target_metadata = Base.metadata


def _database() -> tuple[str, str]:
    """The URL and schema to migrate: the caller's, else the application's."""
    attributes = context.config.attributes
    if "database_url" in attributes:
        return attributes["database_url"], attributes["schema"]

    from composer_config import settings

    return settings.database_url, settings.silver_schema


def _run(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_offline() -> None:
    """Emit SQL to stdout instead of running it (``alembic upgrade --sql``)."""
    url, _schema = _database()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    # A caller running migrations in-process (tests, the rebuild's stamp) hands
    # us its own connection so the work joins its transaction.
    connection = context.config.attributes.get("connection")
    if connection is not None:
        _run(connection)
        return

    url, schema = _database()
    engine = get_engine(url, schema=schema)
    if engine.dialect.name == "postgresql":
        # The pinned search_path names a schema that may not exist yet; create
        # it so `alembic upgrade head` is the whole bootstrap for a fresh
        # database. Unqualified DDL below then lands inside it.
        with engine.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
    with engine.connect() as conn:
        _run(conn)
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
