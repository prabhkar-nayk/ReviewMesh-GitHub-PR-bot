"""
SQLAlchemy async session factory for ReviewMesh.

Usage
-----
In application startup::

    from shared.db.session import init_engine, get_async_session

    init_engine(settings.DATABASE_URL)

In a FastAPI dependency or service function::

    async with get_async_session() as session:
        result = await session.execute(select(ReviewRun).where(...))

Notes
-----
* We use the async driver (``postgresql+psycopg`` with the asyncio dialect)
  so that all I/O is non-blocking.
* ``expire_on_commit=False`` is set to avoid lazy-load errors after committing
  inside async context managers.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

logger = logging.getLogger(__name__)

# Module-level singletons — initialised once at application startup via init_engine().
_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def init_engine(database_url: str, *, echo: bool = False, pool_size: int = 10) -> None:
    """
    Initialise the global async SQLAlchemy engine.

    Must be called once during application startup before any database
    operations are attempted.  Calling it a second time replaces the existing
    engine (useful in tests).

    Parameters
    ----------
    database_url:
        A SQLAlchemy-compatible async URL, e.g.
        ``postgresql+psycopg://user:pass@host/dbname``.
    echo:
        When ``True``, all SQL statements are logged at DEBUG level.
        Enable only during development; never in production.
    pool_size:
        Number of persistent connections maintained in the pool.
    """
    global _engine, _session_factory

    if not database_url.startswith("postgresql+psycopg"):
        logger.warning(
            "DATABASE_URL does not use the psycopg async driver; "
            "async operations may not work correctly. "
            "Expected URL starting with 'postgresql+psycopg'."
        )

    _engine = create_async_engine(
        database_url,
        echo=echo,
        pool_size=pool_size,
        max_overflow=20,
        pool_pre_ping=True,  # Recycle stale connections automatically.
    )
    _session_factory = async_sessionmaker(
        bind=_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
        autocommit=False,
    )
    logger.info("Database engine initialised.", extra={"pool_size": pool_size})


def get_engine() -> AsyncEngine:
    """Return the global engine; raises if ``init_engine`` has not been called."""
    if _engine is None:
        raise RuntimeError(
            "Database engine has not been initialised. "
            "Call shared.db.session.init_engine() during application startup."
        )
    return _engine


@asynccontextmanager
async def get_async_session() -> AsyncGenerator[AsyncSession, None]:
    """
    Async context manager that yields a database session.

    Commits on clean exit, rolls back on exception.

    Example
    -------
    ::

        async with get_async_session() as session:
            session.add(my_object)
            # session.commit() called automatically on exit
    """
    if _session_factory is None:
        raise RuntimeError(
            "Database session factory has not been initialised. "
            "Call shared.db.session.init_engine() during application startup."
        )

    async with _session_factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def close_engine() -> None:
    """
    Dispose the global engine and all pool connections.

    Call this during application shutdown to ensure all connections are closed
    gracefully (important for avoiding connection leak warnings in tests).
    """
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
        _engine = None
        _session_factory = None
        logger.info("Database engine disposed.")
