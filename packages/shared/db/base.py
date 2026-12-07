"""
SQLAlchemy 2.0 declarative base for ReviewMesh.

All ORM models must inherit from ``Base``.  The ``metadata`` object is shared
with Alembic via ``env.py``.
"""

from __future__ import annotations

from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Project-wide SQLAlchemy declarative base."""
