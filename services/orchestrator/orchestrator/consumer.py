"""
Redis Streams consumer, XAUTOCLAIM crash-recovery claimer, and DLQ handler.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from opentelemetry import trace
from redis.asyncio import Redis
from redis.exceptions import ResponseError
from redis.exceptions import TimeoutError as RedisTimeoutError
from shared.db.session import get_async_session
from shared.logging import bind_trace_context, clear_trace_context, get_logger
from shared.metrics import RUN_DURATION_SECONDS
from shared.schemas import RunStatus
from shared.telemetry import extract_trace_context

from .config import OrchestratorSettings
from .recovery import (
    get_or_create_review_run,
    mark_review_run_status,
    run_or_resume_workflow,
)

logger = get_logger(__name__)

RunLookupFn = Callable[[dict[str, Any]], Awaitable[UUID]]
RunStatusFn = Callable[[UUID, RunStatus], Awaitable[None]]


def _decode(raw: bytes | str) -> str:
    return raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)


def parse_job_fields(fields: dict[Any, Any]) -> dict[str, Any]:
    """Extract the normalized job dictionary from a Redis Stream entry."""
    decoded = {_decode(k): _decode(v) for k, v in fields.items()}
    if "data" in decoded:
        parsed = json.loads(decoded["data"])
        if isinstance(parsed, dict):
            return parsed
    return decoded


async def ensure_consumer_group(
    redis_client: Redis, *, stream_name: str, group_name: str
) -> None:
    """Create the Redis Stream and consumer group if they do not exist."""
    try:
        await redis_client.xgroup_create(
            name=stream_name,
            groupname=group_name,
            id="0",
            mkstream=True,
        )
        logger.info(
            "Created Redis consumer group",
            stream=stream_name,
            group=group_name,
        )
    except ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise


async def _default_get_or_create_run(job: dict[str, Any]) -> UUID:
    async with get_async_session() as session:
        return await get_or_create_review_run(session, job)


async def _default_mark_status(run_id: UUID, status: RunStatus) -> None:
    async with get_async_session() as session:
        await mark_review_run_status(session, run_id=run_id, status=status)


async def move_to_dlq(
    redis_client: Redis,
    *,
    settings: OrchestratorSettings,
    message_id: str,
    fields: dict[Any, Any],
    error: str,
    retry_count: int,
) -> str:
    """
    Publish an unrecoverable message to ``reviewmesh:dlq``, XACK the original
    message on ``reviewmesh:jobs``, and clear its retry counter.
    """
    decoded = {_decode(k): _decode(v) for k, v in fields.items()}
    dlq_fields: dict[Any, Any] = {
        **decoded,
        "original_stream": settings.redis_stream_name,
        "original_message_id": message_id,
        "retry_count": str(retry_count),
        "error": error[:2000],
        "failed_at": datetime.now(UTC).isoformat(),
    }
    dlq_id = await redis_client.xadd(
        name=settings.redis_dlq_stream_name,
        fields=dlq_fields,
    )
    await redis_client.xack(
        settings.redis_stream_name,
        settings.redis_consumer_group,
        message_id,
    )
    await redis_client.hdel(settings.redis_retry_hash, message_id)
    dlq_id_str = _decode(dlq_id)
    logger.error(
        "Moved message to dead-letter stream after max retries",
        message_id=message_id,
        dlq_stream=settings.redis_dlq_stream_name,
        dlq_id=dlq_id_str,
        retry_count=retry_count,
        error=error,
    )
    return dlq_id_str


async def process_message(
    redis_client: Redis,
    graph: Any,
    settings: OrchestratorSettings,
    *,
    message_id: bytes | str,
    fields: dict[Any, Any],
    get_run_fn: RunLookupFn = _default_get_or_create_run,
    mark_status_fn: RunStatusFn = _default_mark_status,
) -> bool:
    """
    Process one Redis Stream message.

    Returns ``True`` on success (XACKed), ``False`` on failure (either left
    pending for retry or moved to DLQ + XACKed after ``max_retries``).
    """
    msg_id = _decode(message_id)
    run_id: UUID | None = None
    trace_id = ""
    started = time.perf_counter()
    parent_ctx = extract_trace_context(fields)
    tracer = trace.get_tracer(__name__)
    with tracer.start_as_current_span(
        "orchestrator.process_job", context=parent_ctx
    ) as span:
        try:
            job = parse_job_fields(fields)
            trace_id = str(job.get("trace_id") or "")
            span.set_attribute("reviewmesh.trace_id", trace_id)
            span.set_attribute("reviewmesh.message_id", msg_id)
            bind_trace_context(trace_id=trace_id, message_id=msg_id)

            run_id = await get_run_fn(job)
            span.set_attribute("reviewmesh.run_id", str(run_id))
            bind_trace_context(trace_id=trace_id, run_id=str(run_id), message_id=msg_id)

            await run_or_resume_workflow(graph, job=job, run_id=run_id)
            await mark_status_fn(run_id, RunStatus.completed)

            await redis_client.xack(
                settings.redis_stream_name,
                settings.redis_consumer_group,
                msg_id,
            )
            await redis_client.hdel(settings.redis_retry_hash, msg_id)
            RUN_DURATION_SECONDS.labels(status="completed").observe(
                time.perf_counter() - started
            )
            logger.info("Completed review run and XACKed job", run_id=str(run_id))
            return True

        except Exception as exc:
            RUN_DURATION_SECONDS.labels(status="failed").observe(
                time.perf_counter() - started
            )
            retry_count = int(
                await redis_client.hincrby(settings.redis_retry_hash, msg_id, 1)
            )
            logger.warning(
                "Orchestrator failed processing job",
                message_id=msg_id,
                retry_count=retry_count,
                max_retries=settings.max_retries,
                error=str(exc),
            )
            if retry_count >= settings.max_retries:
                if run_id is not None:
                    try:
                        await mark_status_fn(run_id, RunStatus.failed)
                    except Exception as status_exc:
                        logger.error(
                            "Failed marking ReviewRun as failed",
                            run_id=str(run_id),
                            error=str(status_exc),
                        )
                await move_to_dlq(
                    redis_client,
                    settings=settings,
                    message_id=msg_id,
                    fields=fields,
                    error=str(exc),
                    retry_count=retry_count,
                )
            return False
        finally:
            clear_trace_context()


async def claim_stale_messages(
    redis_client: Redis,
    graph: Any,
    settings: OrchestratorSettings,
    *,
    get_run_fn: RunLookupFn = _default_get_or_create_run,
    mark_status_fn: RunStatusFn = _default_mark_status,
) -> int:
    """
    Claim idle pending messages via ``XAUTOCLAIM`` and process each one.

    Returns the number of claimed messages processed.
    """
    claimed_count = 0
    next_start_id = "0-0"

    while True:
        result = await redis_client.xautoclaim(
            name=settings.redis_stream_name,
            groupname=settings.redis_consumer_group,
            consumername=settings.consumer_name,
            min_idle_time=settings.claim_idle_ms,
            start_id=next_start_id,
            count=10,
        )
        # redis-py returns (next_start_id, messages, deleted_ids)
        next_cursor, messages = result[0], result[1]
        if not messages:
            break

        for msg_id, fields in messages:
            if not fields:
                continue
            claimed_count += 1
            logger.info(
                "Claimed stale pending message via XAUTOCLAIM",
                message_id=_decode(msg_id),
                consumer=settings.consumer_name,
            )
            await process_message(
                redis_client,
                graph,
                settings,
                message_id=msg_id,
                fields=fields,
                get_run_fn=get_run_fn,
                mark_status_fn=mark_status_fn,
            )

        next_cursor_str = _decode(next_cursor)
        if next_cursor_str == "0-0":
            break
        next_start_id = next_cursor_str

    return claimed_count


async def claimer_loop(
    redis_client: Redis,
    graph: Any,
    settings: OrchestratorSettings,
    stop_event: asyncio.Event,
) -> None:
    """Background task that periodically reclaims stale jobs via XAUTOCLAIM."""
    logger.info(
        "Started background XAUTOCLAIM claimer",
        idle_ms=settings.claim_idle_ms,
        interval_seconds=settings.claim_interval_seconds,
    )
    while not stop_event.is_set():
        try:
            await claim_stale_messages(redis_client, graph, settings)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("Background claimer iteration failed", error=str(exc))

        try:
            await asyncio.wait_for(
                stop_event.wait(), timeout=settings.claim_interval_seconds
            )
        except TimeoutError:
            continue


async def consume_loop(
    redis_client: Redis,
    graph: Any,
    settings: OrchestratorSettings,
    stop_event: asyncio.Event,
) -> None:
    """Main XREADGROUP loop reading new jobs from ``reviewmesh:jobs``."""
    logger.info(
        "Started Redis Streams consumer loop",
        stream=settings.redis_stream_name,
        group=settings.redis_consumer_group,
        consumer=settings.consumer_name,
    )
    while not stop_event.is_set():
        try:
            try:
                entries = await redis_client.xreadgroup(
                    groupname=settings.redis_consumer_group,
                    consumername=settings.consumer_name,
                    streams={settings.redis_stream_name: ">"},
                    count=1,
                    block=settings.read_block_ms,
                )
            except (TimeoutError, RedisTimeoutError):
                logger.debug("No messages available")
                continue

            if not isinstance(entries, list):
                continue
            for stream_entry in entries:
                if (
                    not isinstance(stream_entry, (list, tuple))
                    or len(stream_entry) != 2
                ):
                    continue
                _stream_name, messages = stream_entry
                for msg_id, fields in messages:
                    await process_message(
                        redis_client,
                        graph,
                        settings,
                        message_id=msg_id,
                        fields=fields,
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("Consumer loop iteration failed", error=str(exc))
            await asyncio.sleep(1.0)
