"""
Redis Streams producer for publishing validated GitHub webhook jobs.
"""

from __future__ import annotations

import json
from typing import Any

from redis.asyncio import Redis
from shared.metrics import QUEUE_DEPTH
from shared.telemetry import inject_traceparent


async def enqueue_webhook_event(
    redis_client: Redis,
    *,
    stream_name: str,
    delivery_id: str,
    event_type: str,
    trace_id: str,
    payload: dict[str, Any],
) -> str:
    """
    Publish a validated webhook job onto the configured Redis Stream.

    Returns the generated Redis Stream entry ID.
    """
    action = payload.get("action")
    installation = payload.get("installation") or {}
    repository = payload.get("repository") or {}
    pull_request = payload.get("pull_request") or {}
    issue = payload.get("issue") or {}
    head = pull_request.get("head") or {}

    installation_id = installation.get("id")
    repository_id = repository.get("id")
    repo = repository.get("full_name")
    pr_number = pull_request.get("number") or issue.get("number")
    head_sha = head.get("sha")

    job_payload: dict[str, Any] = {
        "delivery_id": delivery_id,
        "installation_id": installation_id,
        "repo": repo,
        "repository_id": repository_id,
        "pr_number": pr_number,
        "head_sha": head_sha,
        "trace_id": trace_id,
        "event_type": event_type,
        "action": action,
        "command": payload.get("_command"),
        "command_arg": payload.get("_command_arg"),
        "payload": payload,
    }

    stream_fields = inject_traceparent(
        {
            "delivery_id": delivery_id,
            "installation_id": "" if installation_id is None else str(installation_id),
            "repo": repo or "",
            "pr_number": "" if pr_number is None else str(pr_number),
            "head_sha": head_sha or "",
            "trace_id": trace_id,
            "event_type": event_type,
            "data": json.dumps(job_payload, separators=(",", ":")),
        }
    )

    entry_id: bytes | str = await redis_client.xadd(
        name=stream_name,
        fields=stream_fields,
    )
    try:
        xlen = await redis_client.xlen(stream_name)
        if isinstance(xlen, int):
            QUEUE_DEPTH.labels(stream=stream_name).set(xlen)
    except Exception:
        pass
    if isinstance(entry_id, bytes):
        return entry_id.decode("utf-8")
    return entry_id
