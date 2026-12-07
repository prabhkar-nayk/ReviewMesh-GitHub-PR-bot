"""
Alembic environment script for ReviewMesh.

Supports both online (direct-connection) and offline (SQL-script-generation)
migration modes.  The database URL is read from the DATABASE_URL environment
variable so that secrets never have to be committed to source control.
"""

from __future__ import annotations

import os
import sys
from logging.config import fileConfig
from pathlib import Path

# ---------------------------------------------------------------------------
# Ensure the monorepo's `packages/` directory is on sys.path so that
# `import shared` resolves correctly regardless of the working directory
# from which `alembic` is invoked.
# ---------------------------------------------------------------------------
_packages_dir = Path(__file__).resolve().parents[2]  # …/reviewmesh/packages
if str(_packages_dir) not in sys.path:
    sys.path.insert(0, str(_packages_dir))

from alembic import context
from sqlalchemy import engine_from_config, pool

import shared.db.models  # noqa: F401 — registers all mapped classes

# ---------------------------------------------------------------------------
# Import the shared metadata so Alembic can compare the current schema
# against what the ORM declares.
# ---------------------------------------------------------------------------
# NOTE: importing models is mandatory — it registers all ORM classes with
# Base.metadata before Alembic inspects it.
from shared.db.base import Base

# ---------------------------------------------------------------------------
# Alembic Config object (wraps alembic.ini).
# ---------------------------------------------------------------------------
config = context.config

# Inject Python logging configuration from alembic.ini.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Override the sqlalchemy.url from the DATABASE_URL environment variable.
# This keeps secrets out of alembic.ini and version control.
_database_url = os.environ.get("DATABASE_URL")
if _database_url:
    # Alembic expects a synchronous URL for engine_from_config; convert if needed.
    # For the async online mode we build the engine directly below.
    _sync_url = _database_url.replace("postgresql+psycopg://", "postgresql+psycopg://")
    config.set_main_option("sqlalchemy.url", _sync_url)

target_metadata = Base.metadata


# ---------------------------------------------------------------------------
# Offline migration (generates SQL script without DB connection)
# ---------------------------------------------------------------------------


def run_migrations_offline() -> None:
    """
    Run migrations in 'offline' mode.

    Emits SQL statements to stdout instead of connecting to a live database.
    Useful for auditing, DBA review, or deploying to environments where the
    migration runner cannot reach the database directly.
    """
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        # Compare server defaults so Alembic detects changes to default values.
        compare_server_default=True,
    )

    with context.begin_transaction():
        context.run_migrations()


# ---------------------------------------------------------------------------
# Online migration (connects to a live database)
# ---------------------------------------------------------------------------


def run_migrations_online() -> None:
    """
    Run migrations in 'online' mode against a live PostgreSQL instance.

    Uses NullPool so that short-lived migration processes don't hold open
    connections after they finish.
    """
    # Build a synchronous engine for Alembic (async engines are not directly
    # supported by Alembic's online runner).
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_server_default=True,
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
