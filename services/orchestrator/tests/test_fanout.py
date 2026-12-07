"""Unit tests for concurrent agent fan-out, timeouts, persistence, and agent apps."""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest
from agent_logic.app import app as logic_app
from agent_security.app import app as security_app
from agent_tests.app import app as agent_tests_app
from fastapi.testclient import TestClient
from orchestrator.config import OrchestratorSettings
from orchestrator.fanout import execute_fan_out
from shared.schemas import (
    AgentStatus,
    AgentTaskRequest,
    AgentTaskResponse,
    AgentType,
    Finding,
    Severity,
)


def _settings(timeout: float = 1.0) -> OrchestratorSettings:
    return OrchestratorSettings(
        database_url="postgresql+psycopg://reviewmesh:reviewmesh@localhost:5432/reviewmesh",
        redis_url="redis://localhost:6379/0",
        agent_timeout_seconds=timeout,
        json_logs=False,
    )


def _sample_finding(agent: AgentType) -> Finding:
    return Finding(
        agent=agent,
        file="src/auth.py",
        line_start=10,
        line_end=12,
        severity=Severity.high,
        category="sql-injection",
        confidence=0.9,
        title="Unsanitized query",
        explanation="User input concatenated into SQL.",
    )


@pytest.mark.asyncio
async def test_fanout_runs_concurrently_and_persists_each_task() -> None:
    active = 0
    max_active = 0
    persisted: list[tuple[str, AgentStatus]] = []

    class _ConcurrentCaller:
        async def analyze(
            self, *, agent_name: str, request: AgentTaskRequest
        ) -> AgentTaskResponse:
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.05)
            active -= 1
            agent_enum = AgentType(agent_name)
            return AgentTaskResponse(
                task_id=request.task_id,
                agent=agent_enum,
                status=AgentStatus.completed,
                findings=[_sample_finding(agent_enum)],
                tokens_used=100,
                cost_usd=0.002,
            )

    async def _persist(
        _run_id, agent_name, status, _latency_ms, _tokens, _cost, _error
    ) -> None:
        persisted.append((agent_name, status))

    results, notices = await execute_fan_out(
        run_id=uuid4(),
        repository_id=1,
        pr_number=2,
        head_sha="a" * 40,
        trace_id="trace-1",
        plan={"agents": ["logic", "security", "tests"], "code_chunks": []},
        existing_results=None,
        settings=_settings(),
        caller=_ConcurrentCaller(),
        persist_fn=_persist,
    )

    assert max_active == 3  # all 3 ran concurrently
    assert notices == []
    assert len(persisted) == 3
    assert all(st == AgentStatus.completed for _, st in persisted)
    assert all(len(results[a]["findings"]) == 1 for a in ("logic", "security", "tests"))


@pytest.mark.asyncio
async def test_fanout_isolates_timeout_and_invalid_json_preserving_survivors() -> None:
    persisted: dict[str, AgentStatus] = {}

    class _FaultyCaller:
        async def analyze(
            self, *, agent_name: str, request: AgentTaskRequest
        ) -> AgentTaskResponse:
            if agent_name == "security":
                await asyncio.sleep(2.0)  # triggers wait_for timeout
            if agent_name == "tests":
                return AgentTaskResponse.model_validate_json("{not valid json")
            return AgentTaskResponse(
                task_id=request.task_id,
                agent=AgentType.logic,
                status=AgentStatus.completed,
                findings=[_sample_finding(AgentType.logic)],
                tokens_used=50,
                cost_usd=0.001,
            )

    async def _persist(
        _run_id, agent_name, status, _latency_ms, _tokens, _cost, _error
    ) -> None:
        persisted[agent_name] = status

    results, notices = await execute_fan_out(
        run_id=uuid4(),
        repository_id=1,
        pr_number=2,
        head_sha="a" * 40,
        trace_id="trace-2",
        plan={"agents": ["logic", "security", "tests"], "code_chunks": []},
        existing_results=None,
        settings=_settings(timeout=0.05),
        caller=_FaultyCaller(),
        persist_fn=_persist,
    )

    assert persisted["logic"] == AgentStatus.completed
    assert persisted["security"] == AgentStatus.timed_out
    assert persisted["tests"] == AgentStatus.failed
    assert len(results["logic"]["findings"]) == 1
    assert results["security"]["findings"] == []
    assert results["tests"]["findings"] == []
    assert len(notices) == 2


@pytest.mark.asyncio
async def test_fanout_skips_already_completed_agents_on_resume() -> None:
    called: list[str] = []

    class _TrackingCaller:
        async def analyze(
            self, *, agent_name: str, request: AgentTaskRequest
        ) -> AgentTaskResponse:
            called.append(agent_name)
            return AgentTaskResponse(
                task_id=request.task_id,
                agent=AgentType(agent_name),
                status=AgentStatus.completed,
                findings=[],
            )

    async def _noop_persist(*_args) -> None:
        return None

    results, _notices = await execute_fan_out(
        run_id=uuid4(),
        repository_id=1,
        pr_number=2,
        head_sha="a" * 40,
        trace_id="trace-3",
        plan={"agents": ["logic", "security", "tests"], "code_chunks": []},
        existing_results={
            "logic": {"agent": "logic", "status": "completed", "findings": []}
        },
        settings=_settings(),
        caller=_TrackingCaller(),
        persist_fn=_noop_persist,
    )

    assert called == ["security", "tests"]
    assert set(results.keys()) == {"logic", "security", "tests"}


@pytest.mark.parametrize(
    ("app", "expected_agent"),
    [
        (logic_app, "logic"),
        (security_app, "security"),
        (agent_tests_app, "tests"),
    ],
)
def test_agent_service_healthz_and_analyze(app, expected_agent: str) -> None:
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        req_payload = AgentTaskRequest(
            repository_id=1,
            pull_request_number=5,
            agent=AgentType(expected_agent),
            head_sha="a" * 40,
            code_chunks=[{"file": "a.py", "diff": "+x = 1"}],
            trace_id="trace-smoke",
        ).model_dump(mode="json")
        resp = client.post("/analyze", json=req_payload)
        assert resp.status_code == 200
        data = resp.json()
        assert data["agent"] == expected_agent
        assert data["status"] == "completed"
