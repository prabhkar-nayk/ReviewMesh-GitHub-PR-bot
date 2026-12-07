"""Unit and M2 Exit Gate tests for budgets, anchoring, and end-to-end orchestration."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from langgraph.checkpoint.memory import MemorySaver
from orchestrator import graph as graph_module
from orchestrator.budgets import check_run_budget, record_run_usage_and_check_daily_cap
from orchestrator.config import OrchestratorSettings
from orchestrator.graph import build_review_graph
from orchestrator.recovery import run_or_resume_workflow
from shared.schemas import AgentStatus, AgentTaskResponse, AgentType, Finding, Severity


def _settings(**overrides) -> OrchestratorSettings:
    return OrchestratorSettings(
        database_url="postgresql+psycopg://reviewmesh:reviewmesh@localhost:5432/reviewmesh",
        redis_url="redis://localhost:6379/0",
        json_logs=False,
        **overrides,
    )


def test_check_run_budget_halts_on_0001_cap() -> None:
    cfg = _settings(run_max_cost_usd=0.001)
    res = check_run_budget(
        {
            "logic": {"tokens_used": 500, "cost_usd": 0.0008},
            "security": {"tokens_used": 600, "cost_usd": 0.0007},
        },
        cfg,
    )
    assert res.exceeded is True
    assert res.total_cost_usd == 0.0015
    assert res.notice is not None and "$0.0010" in res.notice


@pytest.mark.asyncio
async def test_daily_repo_budget_pauses_repo_automatically() -> None:
    session = MagicMock()
    # 1. update ReviewRun, 2. sum daily spend -> 5.25, 3. select daily_budget_usd -> (5.00, False), 4. update Repository
    res_update_run = MagicMock()
    res_daily_sum = MagicMock()
    res_daily_sum.scalar_one.return_value = 5.25
    res_repo = MagicMock()
    res_repo.first.return_value = MagicMock(daily_budget_usd=5.00, pause_state=False)
    res_pause = MagicMock()
    session.execute = AsyncMock(
        side_effect=[res_update_run, res_daily_sum, res_repo, res_pause]
    )

    notice = await record_run_usage_and_check_daily_cap(
        session,
        review_run_id=uuid4(),
        repository_id=42,
        total_tokens=1000,
        total_cost_usd=0.50,
    )
    assert notice is not None
    assert "paused automatically" in notice
    assert session.execute.await_count == 4


@pytest.mark.asyncio
async def test_m2_exit_gate_multi_file_pr_with_bad_anchor_and_0001_budget_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Part A: All 3 agents on multi-file PR; seeded bad line number is caught & dropped
    class _MultiFileCaller:
        def __init__(self, _endpoints) -> None:
            pass

        async def analyze(self, *, agent_name: str, request) -> AgentTaskResponse:
            agent = AgentType(agent_name)
            findings = [
                Finding(
                    agent=agent,
                    file="src/auth.py",
                    line_start=2,
                    line_end=2,
                    severity=Severity.high,
                    category=f"{agent_name}-issue",
                    confidence=0.9,
                    title=f"{agent_name} finding",
                    explanation="Valid anchored finding.",
                )
            ]
            if agent == AgentType.security:
                # Seeded hallucinated line number outside diff hunk
                findings.append(
                    Finding(
                        agent=agent,
                        file="src/auth.py",
                        line_start=999,
                        line_end=999,
                        severity=Severity.critical,
                        category="hallucinated",
                        confidence=0.95,
                        title="Bad line",
                        explanation="Out of diff hunk.",
                    )
                )
            return AgentTaskResponse(
                task_id=request.task_id,
                agent=agent,
                status=AgentStatus.completed,
                findings=findings,
                tokens_used=100,
                cost_usd=0.0001,
            )

    monkeypatch.setattr(graph_module, "HttpAgentCaller", _MultiFileCaller)
    monkeypatch.setattr(
        graph_module, "get_settings", lambda: _settings(run_max_cost_usd=0.50)
    )

    async def fake_fetch(state):
        return {
            "context": {
                "repo": state["repo"],
                "changed_files": [
                    {
                        "path": "src/auth.py",
                        "diff": "@@ -0,0 +1,3 @@\n+def login():\n+    return True\n+pass\n",
                    },
                    {
                        "path": "src/db.py",
                        "diff": "@@ -0,0 +1,2 @@\n+def q():\n+    return 1\n",
                    },
                ],
            },
            "status": "context_fetched",
        }

    graph = build_review_graph(
        checkpointer=MemorySaver(),
        node_overrides={"fetch_context": fake_fetch},
    )
    final = await run_or_resume_workflow(
        graph,
        job={
            "delivery_id": "m2-gate-1",
            "installation_id": 1,
            "repo": "acme/app",
            "repository_id": 10,
            "pr_number": 99,
            "head_sha": "a" * 40,
            "trace_id": "trace-m2-1",
        },
        run_id=uuid4(),
    )
    assert final["status"] == "completed"
    assert final["hallucinated_anchors_dropped"] == 1
    assert (
        len(final["inline_findings"]) == 1
    )  # 3 valid overlapping findings merged into 1

    # Part B: $0.001 run cap halts cleanly with a notice (skipping aggregate)
    class _ExpensiveCaller(_MultiFileCaller):
        async def analyze(self, *, agent_name: str, request) -> AgentTaskResponse:
            resp = await super().analyze(agent_name=agent_name, request=request)
            resp.cost_usd = 0.002
            return resp

    monkeypatch.setattr(graph_module, "HttpAgentCaller", _ExpensiveCaller)
    monkeypatch.setattr(
        graph_module, "get_settings", lambda: _settings(run_max_cost_usd=0.001)
    )

    aggregate_called = []

    async def track_aggregate(_state):
        aggregate_called.append("called")
        return {}

    capped_graph = build_review_graph(
        checkpointer=MemorySaver(),
        node_overrides={
            "fetch_context": fake_fetch,
            "aggregate": track_aggregate,
        },
    )
    capped_final = await run_or_resume_workflow(
        capped_graph,
        job={
            "delivery_id": "m2-gate-2",
            "installation_id": 1,
            "repo": "acme/app",
            "repository_id": 10,
            "pr_number": 100,
            "head_sha": "b" * 40,
            "trace_id": "trace-m2-2",
        },
        run_id=uuid4(),
    )
    assert capped_final["status"] == "completed"
    assert aggregate_called == []
    assert any("exceeded per-run cap" in n for n in capped_final["run_notices"])
