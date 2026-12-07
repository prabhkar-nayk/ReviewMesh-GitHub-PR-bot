"""
PostgreSQL checkpointing helpers and ReviewRun lifecycle management.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote
from uuid import UUID, uuid4

import psycopg
from psycopg import sql
from shared.db.models import ReviewRun
from shared.db.repositories import ensure_installation_and_repository
from shared.logging import get_logger
from shared.schemas import RunStatus
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .graph import ReviewGraphState

logger = get_logger(__name__)


def to_psycopg_conn_string(database_url: str, schema: str | None = None) -> str:
    """
    Convert a SQLAlchemy ``postgresql+psycopg://...`` URL to a libpq DSN
    compatible with ``AsyncPostgresSaver.from_conn_string()``.
    """
    conn = database_url.replace("postgresql+psycopg://", "postgresql://", 1)
    if schema:
        separator = "&" if "?" in conn else "?"
        opts = quote(f"-csearch_path={schema},public", safe="")
        conn = f"{conn}{separator}options={opts}"
    return conn


async def ensure_langgraph_schema(database_url: str, schema: str) -> None:
    """Create the dedicated PostgreSQL schema for LangGraph checkpoints if missing."""
    conn_str = to_psycopg_conn_string(database_url)
    async with await psycopg.AsyncConnection.connect(conn_str, autocommit=True) as conn:
        await conn.execute(
            sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema))
        )


async def get_or_create_review_run(session: AsyncSession, job: dict[str, Any]) -> UUID:
    """
    Look up an existing ``ReviewRun`` for a claimed/replayed job or create one.

    Lookup order:
      1. By ``trace_id`` (matches the originating webhook's trace ID).
      2. By ``(repository_id, pull_request_number, head_commit_sha)`` for an
         active (``queued`` or ``running``) run.
      3. Otherwise inserts a new ``ReviewRun`` in ``running`` state.
    """
    trace_id = str(job.get("trace_id") or uuid4().hex)
    stmt = select(ReviewRun.id).where(ReviewRun.trace_id == trace_id).limit(1)
    existing_id = (await session.execute(stmt)).scalar_one_or_none()
    if existing_id is not None:
        return existing_id

    repository_id = job.get("repository_id")
    pr_number = job.get("pr_number")
    head_sha = job.get("head_sha") or ("0" * 40)

    if isinstance(repository_id, int) and isinstance(pr_number, int):
        active_stmt = (
            select(ReviewRun.id)
            .where(
                ReviewRun.repository_id == repository_id,
                ReviewRun.pull_request_number == pr_number,
                ReviewRun.head_commit_sha == head_sha,
                ReviewRun.status.in_([RunStatus.queued.value, RunStatus.running.value]),
            )
            .limit(1)
        )
        active_id = (await session.execute(active_stmt)).scalar_one_or_none()
        if active_id is not None:
            return active_id

    if not isinstance(repository_id, int):
        raise ValueError("Job payload missing integer repository_id")

    repo_name = str(job.get("repo") or f"unknown/{repository_id}")
    raw_inst_id = job.get("installation_id")
    payload = job.get("payload") if isinstance(job.get("payload"), dict) else {}
    if not isinstance(raw_inst_id, int):
        raw_inst_id = (payload.get("installation") or {}).get("id")
    owner_login = ((payload.get("repository") or {}).get("owner") or {}).get("login")

    await ensure_installation_and_repository(
        session,
        repository_id=repository_id,
        repository_name=repo_name,
        installation_id=raw_inst_id if isinstance(raw_inst_id, int) else None,
        account_name=str(owner_login) if owner_login else None,
    )

    run_id = uuid4()
    new_run = ReviewRun(
        id=run_id,
        repository_id=repository_id,
        pull_request_number=int(pr_number or 1),
        head_commit_sha=str(head_sha)[:40],
        trigger=str(job.get("action") or "webhook"),
        status=RunStatus.running.value,
        trace_id=trace_id,
        started_at=datetime.now(UTC),
    )
    session.add(new_run)
    await session.flush()
    return run_id


async def mark_review_run_status(
    session: AsyncSession,
    *,
    run_id: UUID,
    status: RunStatus,
) -> None:
    """Update a ``ReviewRun`` row's status and terminal ``ended_at`` timestamp."""
    values: dict[str, Any] = {"status": status.value}
    if status in {RunStatus.completed, RunStatus.failed, RunStatus.cancelled}:
        values["ended_at"] = datetime.now(UTC)
    stmt = update(ReviewRun).where(ReviewRun.id == run_id).values(**values)
    await session.execute(stmt)


async def run_or_resume_workflow(
    graph: Any,
    *,
    job: dict[str, Any],
    run_id: UUID,
) -> dict[str, Any]:
    """
    Invoke or resume the LangGraph workflow for ``run_id``.

    Uses ``thread_id = str(run_id)``. If a checkpoint already exists with
    pending nodes (``snapshot.next``), passes ``None`` as input so LangGraph
    resumes from the last completed node without re-running finished nodes.
    """
    config = {"configurable": {"thread_id": str(run_id)}}
    snapshot = await graph.aget_state(config)

    if snapshot is not None and snapshot.values:
        if not snapshot.next:
            logger.info(
                "LangGraph thread already completed; skipping re-execution",
                run_id=str(run_id),
            )
            return dict(snapshot.values)
        logger.info(
            "Resuming LangGraph workflow from checkpoint",
            run_id=str(run_id),
            next_nodes=list(snapshot.next),
        )
        result = await graph.ainvoke(None, config=config)
        return dict(result)

    initial_state: ReviewGraphState = {
        "run_id": str(run_id),
        "delivery_id": str(job.get("delivery_id") or ""),
        "installation_id": job.get("installation_id"),
        "repository_id": int(job["repository_id"]),
        "repo": str(job.get("repo") or ""),
        "pr_number": int(job.get("pr_number") or 1),
        "head_sha": str(job.get("head_sha") or ("0" * 40)),
        "trace_id": str(job.get("trace_id") or ""),
        "context": {},
        "plan": {},
        "run_notices": [],
        "agent_results": {},
        "inline_findings": [],
        "summary_findings": [],
        "aggregated_findings": [],
        "hallucinated_anchors_dropped": 0,
        "posted_comment_ids": [],
        "status": "queued",
    }
    logger.info("Starting new LangGraph workflow", run_id=str(run_id))
    result = await graph.ainvoke(initial_state, config=config)
    return dict(result)
