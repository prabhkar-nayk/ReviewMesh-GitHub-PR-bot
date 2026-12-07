"""
Webhook delivery idempotency persistence helpers.

Uses PostgreSQL ``INSERT ... ON CONFLICT DO NOTHING`` on
``webhook_deliveries.delivery_id`` so concurrent duplicate deliveries are
atomically rejected.
"""

from __future__ import annotations

from shared.constants import PROCESSING_STATUS_PENDING
from shared.db.models import Repository, WebhookDelivery
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession


async def record_webhook_delivery(
    session: AsyncSession,
    *,
    delivery_id: str,
    event_type: str,
    payload_hash: str,
) -> bool:
    """
    Atomically insert a new webhook delivery record.

    Returns ``True`` if the row was inserted (first time seeing this
    ``delivery_id``), or ``False`` if a row with the same ``delivery_id``
    already exists (duplicate delivery).
    """
    stmt = (
        pg_insert(WebhookDelivery)
        .values(
            delivery_id=delivery_id,
            event_type=event_type,
            processing_status=PROCESSING_STATUS_PENDING,
            payload_hash=payload_hash,
        )
        .on_conflict_do_nothing(index_elements=["delivery_id"])
        .returning(WebhookDelivery.delivery_id)
    )
    result = await session.execute(stmt)
    inserted_id = result.scalar_one_or_none()
    return inserted_id is not None


async def update_delivery_status(
    session: AsyncSession,
    *,
    delivery_id: str,
    processing_status: str,
) -> None:
    """Update ``processing_status`` for an existing ``webhook_deliveries`` row."""
    stmt = (
        update(WebhookDelivery)
        .where(WebhookDelivery.delivery_id == delivery_id)
        .values(processing_status=processing_status)
    )
    await session.execute(stmt)


async def is_repository_paused(
    session: AsyncSession,
    *,
    repository_id: int,
) -> bool:
    """Return True if the repository exists and has ``pause_state=True``."""
    stmt = select(Repository.pause_state).where(
        Repository.repository_id == repository_id
    )
    result = await session.execute(stmt)
    paused = result.scalar_one_or_none()
    return bool(paused)
