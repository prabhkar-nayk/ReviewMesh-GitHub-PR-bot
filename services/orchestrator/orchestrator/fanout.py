"""
Concurrent agent fan-out, timeout enforcement, and per-task persistence.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any, Protocol
from uuid import UUID, uuid4

import httpx
from pydantic import ValidationError
from shared.constants import ALL_AGENT_TYPES, DEFAULT_TOOL_BUDGET
from shared.db.models import AgentTask
from shared.db.session import get_async_session
from shared.logging import get_logger
from shared.metrics import AGENT_LATENCY_SECONDS, COST_USD_TOTAL, TOKENS_TOTAL
from shared.schemas import AgentStatus, AgentTaskRequest, AgentTaskResponse, AgentType
from sqlalchemy.ext.asyncio import AsyncSession

from .config import OrchestratorSettings

logger = get_logger(__name__)


class AgentCaller(Protocol):
    """Interface for invoking a remote reviewer agent service."""

    async def analyze(
        self, *, agent_name: str, request: AgentTaskRequest
    ) -> AgentTaskResponse: ...


PersistTaskFn = Callable[
    [UUID, str, AgentStatus, int, int, float, str | None],
    Awaitable[None],
]


class HttpAgentCaller:
    """HTTP client calling ``POST /analyze`` on each agent microservice."""

    def __init__(self, endpoints: dict[str, str]) -> None:
        self._endpoints = {k: v.rstrip("/") for k, v in endpoints.items()}

    async def analyze(
        self, *, agent_name: str, request: AgentTaskRequest
    ) -> AgentTaskResponse:
        base_url = self._endpoints.get(agent_name)
        if not base_url:
            raise ValueError(f"No endpoint configured for agent {agent_name!r}")

        url = f"{base_url}/analyze"
        async with httpx.AsyncClient(timeout=request.timeout_seconds + 5.0) as client:
            resp = await client.post(url, json=request.model_dump(mode="json"))
        resp.raise_for_status()
        # Explicitly validate raw text as JSON against AgentTaskResponse so
        # malformed JSON or schema mismatches raise ValidationError / ValueError.
        return AgentTaskResponse.model_validate_json(resp.text)


async def persist_agent_task(
    session: AsyncSession,
    *,
    task_id: UUID,
    review_run_id: UUID,
    agent_name: str,
    status: AgentStatus,
    latency_ms: int,
    tokens_used: int,
    cost_usd: float,
    error: str | None,
) -> None:
    """Persist a single ``AgentTask`` row to PostgreSQL."""
    row = AgentTask(
        id=task_id,
        review_run_id=review_run_id,
        agent_name=agent_name,
        status=status.value,
        latency_ms=latency_ms,
        tokens_used=tokens_used,
        cost_usd=cost_usd,
        error=error,
    )
    session.add(row)
    await session.flush()


async def _default_persist_task(
    review_run_id: UUID,
    agent_name: str,
    status: AgentStatus,
    latency_ms: int,
    tokens_used: int,
    cost_usd: float,
    error: str | None,
) -> None:
    """Default persistence helper; silently skips if DB engine is uninitialised."""
    try:
        async with get_async_session() as session:
            await persist_agent_task(
                session,
                task_id=uuid4(),
                review_run_id=review_run_id,
                agent_name=agent_name,
                status=status,
                latency_ms=latency_ms,
                tokens_used=tokens_used,
                cost_usd=cost_usd,
                error=error,
            )
    except RuntimeError:
        # Unit tests running the graph without init_engine() should not fail here.
        logger.debug(
            "Skipped AgentTask DB persistence (engine not initialised)",
            agent=agent_name,
        )


def agent_endpoints_from_settings(settings: OrchestratorSettings) -> dict[str, str]:
    """Build the agent-name → base-URL map from OrchestratorSettings."""
    return {
        AgentType.logic.value: settings.agent_logic_url,
        AgentType.security.value: settings.agent_security_url,
        AgentType.tests.value: settings.agent_tests_url,
    }


async def _invoke_one_agent(
    *,
    agent_name: str,
    request: AgentTaskRequest,
    caller: AgentCaller,
    timeout_seconds: float,
) -> tuple[AgentTaskResponse, int]:
    """Invoke a single agent wrapped in ``asyncio.wait_for`` and measure latency."""
    started = time.perf_counter()
    response = await asyncio.wait_for(
        caller.analyze(agent_name=agent_name, request=request),
        timeout=timeout_seconds,
    )
    latency_ms = int((time.perf_counter() - started) * 1000)
    return response, latency_ms


async def execute_fan_out(
    *,
    run_id: UUID,
    repository_id: int,
    pr_number: int,
    head_sha: str,
    trace_id: str,
    plan: dict[str, Any],
    existing_results: dict[str, dict[str, Any]] | None,
    settings: OrchestratorSettings,
    caller: AgentCaller,
    persist_fn: PersistTaskFn = _default_persist_task,
    repo: str | None = None,
    installation_id: int | None = None,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """
    Execute pending reviewer agents concurrently with per-agent timeouts and
    individual ``AgentTask`` persistence.

    Returns ``(updated_agent_results, new_run_notices)``.
    """
    results: dict[str, dict[str, Any]] = dict(existing_results or {})
    notices: list[str] = []

    planned_agents: list[str] = list(plan.get("agents") or ALL_AGENT_TYPES)
    pending_agents = [
        name
        for name in planned_agents
        if (results.get(name) or {}).get("status") != AgentStatus.completed.value
    ]
    if not pending_agents:
        return results, notices

    code_chunks: list[dict[str, Any]] = list(plan.get("code_chunks") or [])
    agent_budgets: dict[str, dict[str, Any]] = dict(plan.get("agent_budgets") or {})
    timeout_seconds = settings.agent_timeout_seconds

    requests: list[tuple[str, AgentTaskRequest]] = []
    context_refs: list[dict[str, Any]] = []
    if repo:
        meta: dict[str, Any] = {"type": "repo_metadata", "repo": repo}
        if installation_id is not None:
            meta["installation_id"] = installation_id
        context_refs.append(meta)

    for agent_name in pending_agents:
        budget = agent_budgets.get(agent_name) or {}
        req = AgentTaskRequest(
            task_id=uuid4(),
            repository_id=repository_id,
            pull_request_number=pr_number,
            agent=AgentType(agent_name),
            head_sha=head_sha if len(head_sha) == 40 else "0" * 40,
            code_chunks=code_chunks,
            context_references=context_refs,
            token_budget=int(
                budget.get("token_budget", settings.planner_total_token_budget)
            ),
            tool_budget=int(budget.get("step_budget", DEFAULT_TOOL_BUDGET)),
            timeout_seconds=max(1, int(timeout_seconds)),
            trace_id=trace_id or str(run_id),
        )
        requests.append((agent_name, req))

    raw_outcomes = await asyncio.gather(
        *(
            _invoke_one_agent(
                agent_name=agent_name,
                request=req,
                caller=caller,
                timeout_seconds=timeout_seconds,
            )
            for agent_name, req in requests
        ),
        return_exceptions=True,
    )

    for (agent_name, _req), outcome in zip(requests, raw_outcomes, strict=True):
        if isinstance(outcome, BaseException):
            if isinstance(outcome, (TimeoutError, asyncio.TimeoutError)):
                status_val = AgentStatus.timed_out
                error_msg = f"Agent {agent_name} timed out after {timeout_seconds}s"
            elif isinstance(outcome, (ValidationError, ValueError)):
                status_val = AgentStatus.failed
                error_msg = f"Agent {agent_name} returned invalid response: {outcome}"
            else:
                status_val = AgentStatus.failed
                error_msg = f"Agent {agent_name} failed: {outcome}"

            logger.warning(
                "Agent task did not succeed during fan-out",
                run_id=str(run_id),
                agent=agent_name,
                status=status_val.value,
                error=error_msg,
            )
            notices.append(error_msg)
            results[agent_name] = {
                "agent": agent_name,
                "status": status_val.value,
                "findings": [],
                "tokens_used": 0,
                "cost_usd": 0.0,
                "error": error_msg,
            }
            await persist_fn(
                run_id,
                agent_name,
                status_val,
                int(timeout_seconds * 1000)
                if status_val == AgentStatus.timed_out
                else 0,
                0,
                0.0,
                error_msg,
            )
            continue

        response, latency_ms = outcome
        AGENT_LATENCY_SECONDS.labels(
            agent=agent_name, status=response.status.value
        ).observe(latency_ms / 1000.0)
        if response.tokens_used > 0:
            TOKENS_TOTAL.labels(agent=agent_name).inc(response.tokens_used)
        if response.cost_usd > 0:
            COST_USD_TOTAL.labels(agent=agent_name).inc(response.cost_usd)

        findings_dicts = [f.model_dump(mode="json") for f in response.findings]
        if response.status != AgentStatus.completed:
            err = (
                response.error
                or f"Agent {agent_name} ended with status {response.status.value}"
            )
            notices.append(err)
        results[agent_name] = {
            "agent": agent_name,
            "status": response.status.value,
            "findings": findings_dicts,
            "tokens_used": response.tokens_used,
            "cost_usd": response.cost_usd,
            "error": response.error,
        }
        await persist_fn(
            run_id,
            agent_name,
            response.status,
            latency_ms,
            response.tokens_used,
            response.cost_usd,
            response.error,
        )

    return results, notices
