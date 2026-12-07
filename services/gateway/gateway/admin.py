"""
Token-authenticated administrative routes for the ReviewMesh Gateway.

Endpoints:
  - POST /admin/pause
  - POST /admin/resume
  - POST /admin/repositories/{repository_id}/pause
  - POST /admin/repositories/{repository_id}/resume
  - GET  /admin/runs
  - POST /admin/runs/{run_id}/replay
"""

from __future__ import annotations

import hmac
import json
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from redis.asyncio import Redis
from shared.db.models import Repository, ReviewRun
from shared.db.session import get_async_session
from shared.logging import get_logger
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .config import GatewaySettings, get_settings
from .metrics import ADMIN_ACTIONS_TOTAL

logger = get_logger(__name__)

router = APIRouter(prefix="/admin", tags=["admin"])

GLOBAL_PAUSE_REDIS_KEY = "reviewmesh:global_pause"


async def _db_session_dep() -> AsyncIterator[AsyncSession]:
    async with get_async_session() as session:
        yield session


def require_admin_token(
    authorization: str | None = Header(default=None, alias="Authorization"),
    settings: GatewaySettings = Depends(get_settings),
) -> str:
    """Validate Bearer token against ``settings.admin_api_token``."""
    expected = settings.admin_api_token
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Admin API is not configured",
        )
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid Bearer token",
        )
    token = authorization.removeprefix("Bearer ").strip()
    if not hmac.compare_digest(token, expected):
        logger.warning("Rejected admin request with invalid Bearer token")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid admin token",
        )
    return token


@router.post("/pause", status_code=status.HTTP_200_OK)
async def pause_global(
    request: Request,
    _: str = Depends(require_admin_token),
) -> dict[str, Any]:
    """Enable the global pause kill-switch in Redis."""
    redis_client: Redis = request.app.state.redis
    await redis_client.set(GLOBAL_PAUSE_REDIS_KEY, "true")
    ADMIN_ACTIONS_TOTAL.labels(action="global_pause").inc()
    logger.info("Global pause enabled via admin API")
    return {"global_paused": True}


@router.post("/resume", status_code=status.HTTP_200_OK)
async def resume_global(
    request: Request,
    _: str = Depends(require_admin_token),
) -> dict[str, Any]:
    """Disable the global pause kill-switch in Redis."""
    redis_client: Redis = request.app.state.redis
    await redis_client.delete(GLOBAL_PAUSE_REDIS_KEY)
    ADMIN_ACTIONS_TOTAL.labels(action="global_resume").inc()
    logger.info("Global pause disabled via admin API")
    return {"global_paused": False}


@router.post("/repositories/{repository_id}/pause", status_code=status.HTTP_200_OK)
async def pause_repository(
    repository_id: int,
    _: str = Depends(require_admin_token),
    session: AsyncSession = Depends(_db_session_dep),
) -> dict[str, Any]:
    """Pause review runs for a specific repository."""
    return await _set_repo_pause(session, repository_id=repository_id, paused=True)


@router.post("/repositories/{repository_id}/resume", status_code=status.HTTP_200_OK)
async def resume_repository(
    repository_id: int,
    _: str = Depends(require_admin_token),
    session: AsyncSession = Depends(_db_session_dep),
) -> dict[str, Any]:
    """Resume review runs for a specific repository."""
    return await _set_repo_pause(session, repository_id=repository_id, paused=False)


async def _set_repo_pause(
    session: AsyncSession, *, repository_id: int, paused: bool
) -> dict[str, Any]:
    stmt = (
        update(Repository)
        .where(Repository.repository_id == repository_id)
        .values(pause_state=paused)
        .returning(
            Repository.repository_id, Repository.repository_name, Repository.pause_state
        )
    )
    result = await session.execute(stmt)
    row = result.first()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Repository {repository_id} not found",
        )
    ADMIN_ACTIONS_TOTAL.labels(action="repo_pause" if paused else "repo_resume").inc()
    logger.info(
        "Updated repository pause state",
        repository_id=repository_id,
        paused=paused,
    )
    return {
        "repository_id": row.repository_id,
        "repository_name": row.repository_name,
        "pause_state": row.pause_state,
    }


@router.get("/runs", status_code=status.HTTP_200_OK)
async def list_runs(
    repository_id: int | None = Query(default=None),
    run_status: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=20, ge=1, le=100),
    _: str = Depends(require_admin_token),
    session: AsyncSession = Depends(_db_session_dep),
) -> dict[str, Any]:
    """List stored review runs, optionally filtered by repository_id and status."""
    stmt = select(ReviewRun).limit(limit)
    if repository_id is not None:
        stmt = stmt.where(ReviewRun.repository_id == repository_id)
    if run_status is not None:
        stmt = stmt.where(ReviewRun.status == run_status)

    result = await session.execute(stmt)
    runs = result.scalars().all()
    ADMIN_ACTIONS_TOTAL.labels(action="list_runs").inc()
    return {
        "runs": [
            {
                "id": str(run.id),
                "repository_id": run.repository_id,
                "pull_request_number": run.pull_request_number,
                "head_commit_sha": run.head_commit_sha,
                "trigger": run.trigger,
                "status": run.status,
                "trace_id": run.trace_id,
                "started_at": run.started_at.isoformat() if run.started_at else None,
                "ended_at": run.ended_at.isoformat() if run.ended_at else None,
                "total_tokens": run.total_tokens,
                "total_cost_usd": float(run.total_cost_usd),
            }
            for run in runs
        ]
    }


@router.post("/runs/{run_id}/replay", status_code=status.HTTP_202_ACCEPTED)
async def replay_run(
    run_id: UUID,
    request: Request,
    _: str = Depends(require_admin_token),
    settings: GatewaySettings = Depends(get_settings),
    session: AsyncSession = Depends(_db_session_dep),
) -> dict[str, Any]:
    """Re-enqueue a stored ReviewRun onto Redis Stream ``reviewmesh:jobs``."""
    stmt = (
        select(ReviewRun, Repository)
        .join(Repository, ReviewRun.repository_id == Repository.repository_id)
        .where(ReviewRun.id == run_id)
    )
    result = await session.execute(stmt)
    row = result.first()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"ReviewRun {run_id} not found",
        )

    run, repo = row
    trace_id = uuid4().hex
    delivery_id = f"replay-{uuid4()}"
    job_payload = {
        "delivery_id": delivery_id,
        "installation_id": repo.installation_id,
        "repo": repo.repository_name,
        "repository_id": run.repository_id,
        "pr_number": run.pull_request_number,
        "head_sha": run.head_commit_sha,
        "trace_id": trace_id,
        "event_type": "replay",
        "action": "replay",
        "replay_of_run_id": str(run.id),
    }

    redis_client: Redis = request.app.state.redis
    entry_id: bytes | str = await redis_client.xadd(
        name=settings.redis_stream_name,
        fields={
            "delivery_id": delivery_id,
            "installation_id": str(repo.installation_id),
            "repo": repo.repository_name,
            "pr_number": str(run.pull_request_number),
            "head_sha": run.head_commit_sha,
            "trace_id": trace_id,
            "event_type": "replay",
            "data": json.dumps(job_payload, separators=(",", ":")),
        },
    )
    stream_entry_id = (
        entry_id.decode("utf-8") if isinstance(entry_id, bytes) else str(entry_id)
    )
    ADMIN_ACTIONS_TOTAL.labels(action="replay_run").inc()
    logger.info(
        "Replayed review run",
        replay_of_run_id=str(run.id),
        trace_id=trace_id,
        stream_entry_id=stream_entry_id,
    )
    return {
        "status": "replayed",
        "replay_of_run_id": str(run.id),
        "delivery_id": delivery_id,
        "trace_id": trace_id,
        "stream_entry_id": stream_entry_id,
    }
