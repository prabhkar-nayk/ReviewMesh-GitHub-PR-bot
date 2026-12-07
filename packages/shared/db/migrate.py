"""
Advisory-locked automatic Alembic schema migration runner for ReviewMesh.

Safe to invoke concurrently from multiple service replicas (Gateway, Orchestrator,
or a pre-start init Job): a PostgreSQL session advisory lock ensures only one
process executes ``alembic upgrade head`` at a time.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config

from ..logging import get_logger

logger = get_logger(__name__)

_MIGRATION_LOCK_ID = 72_839_104
_MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations"


def _to_libpq_dsn(database_url: str) -> str:
    return database_url.replace("postgresql+psycopg://", "postgresql://", 1)


def _run_migrations_sync(database_url: str) -> None:
    libpq_dsn = _to_libpq_dsn(database_url)
    prev_db_url = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = database_url
    try:
        with psycopg.connect(libpq_dsn, autocommit=True, connect_timeout=3) as conn:
            conn.execute("SELECT pg_advisory_lock(%s)", (_MIGRATION_LOCK_ID,))
            try:
                cfg = Config()
                cfg.set_main_option("script_location", str(_MIGRATIONS_DIR))
                cfg.set_main_option("sqlalchemy.url", database_url)
                command.upgrade(cfg, "head")
            finally:
                conn.execute("SELECT pg_advisory_unlock(%s)", (_MIGRATION_LOCK_ID,))
    finally:
        if prev_db_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = prev_db_url


async def ensure_database_migrated(
    database_url: str, *, raise_on_error: bool = True
) -> bool:
    """
    Apply pending Alembic migrations up to ``head`` under a PostgreSQL advisory lock.

    Returns ``True`` if migrations ran cleanly, or ``False`` when
    ``raise_on_error=False`` and the database is unreachable (e.g., offline unit tests).
    """
    try:
        await asyncio.to_thread(_run_migrations_sync, database_url)
        logger.info("PostgreSQL schema migrations verified at head")
        return True
    except Exception as exc:
        if raise_on_error:
            raise
        logger.warning(
            "Skipped automatic schema migration on startup",
            error=str(exc),
        )
        return False
