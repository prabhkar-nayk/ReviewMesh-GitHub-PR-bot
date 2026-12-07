"""
12 Automated Acceptance Scenarios (Appendices D & E) for ReviewMesh.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from collections.abc import Generator
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from gateway import app as gateway_app_module
from gateway.config import GatewaySettings
from langgraph.checkpoint.memory import MemorySaver
from mcp_analysis.config import AnalysisSettings
from mcp_analysis.sandbox import build_k8s_job_manifest
from orchestrator import graph as graph_module
from orchestrator.aggregator import aggregate_findings, reconstruct_unified_diff
from orchestrator.budgets import check_run_budget, record_run_usage_and_check_daily_cap
from orchestrator.config import OrchestratorSettings
from orchestrator.consumer import process_message
from orchestrator.fanout import execute_fan_out
from orchestrator.graph import build_review_graph, fan_out_reviewers_node
from orchestrator.planner import build_review_plan
from orchestrator.recovery import run_or_resume_workflow
from shared.schemas import (
    AgentStatus,
    AgentTaskRequest,
    AgentTaskResponse,
    AgentType,
    Finding,
    Severity,
)

TEST_SECRET = "acceptance-secret"


def _sign(body: bytes) -> str:
    return "sha256=" + hmac.new(TEST_SECRET.encode(), body, hashlib.sha256).hexdigest()


def _gw_settings() -> GatewaySettings:
    return GatewaySettings(
        github_webhook_secret=TEST_SECRET,
        database_url="postgresql+psycopg://reviewmesh:reviewmesh@localhost:5432/reviewmesh",
        redis_url="redis://localhost:6379/0",
        json_logs=False,
    )


def _orch_settings(**overrides) -> OrchestratorSettings:
    return OrchestratorSettings(
        database_url="postgresql+psycopg://reviewmesh:reviewmesh@localhost:5432/reviewmesh",
        redis_url="redis://localhost:6379/0",
        json_logs=False,
        **overrides,
    )


@pytest.fixture()
def gw_client(monkeypatch: pytest.MonkeyPatch) -> Generator[TestClient, None, None]:
    app = gateway_app_module.app
    app.dependency_overrides[gateway_app_module.get_settings] = _gw_settings

    mock_session = AsyncMock()

    async def _fake_db_dep():
        yield mock_session

    app.dependency_overrides[gateway_app_module._db_session_dep] = _fake_db_dep

    mock_redis = MagicMock()
    mock_redis.xadd = AsyncMock(return_value=b"1700000000000-0")
    mock_redis.xlen = AsyncMock(return_value=1)
    mock_redis.get = AsyncMock(return_value=None)
    mock_redis.ping = AsyncMock(return_value=True)

    monkeypatch.setattr(gateway_app_module, "update_delivery_status", AsyncMock())
    monkeypatch.setattr(
        gateway_app_module, "is_repository_paused", AsyncMock(return_value=False)
    )

    with TestClient(app, raise_server_exceptions=True) as tc:
        app.state.redis = mock_redis
        yield tc

    app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# Scenario 1: Signature verification (401 on wrong secret, 202 on valid)
# ---------------------------------------------------------------------------
def test_acc_01_webhook_signature_enforcement(
    gw_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        gateway_app_module, "record_webhook_delivery", AsyncMock(return_value=True)
    )
    body = json.dumps(
        {
            "action": "opened",
            "sender": {"login": "alice", "type": "User"},
            "pull_request": {"number": 1, "draft": False, "head": {"sha": "a" * 40}},
        }
    ).encode()

    bad = gw_client.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-GitHub-Delivery": "acc-1a",
            "X-GitHub-Event": "pull_request",
            "X-Hub-Signature-256": "sha256=wrong",
        },
    )
    assert bad.status_code == 401

    good = gw_client.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-GitHub-Delivery": "acc-1b",
            "X-GitHub-Event": "pull_request",
            "X-Hub-Signature-256": _sign(body),
        },
    )
    assert good.status_code == 202


# ---------------------------------------------------------------------------
# Scenario 2: Redelivered processed webhook -> 200 duplicate, no 2nd queue msg
# ---------------------------------------------------------------------------
def test_acc_02_webhook_redelivery_idempotency(
    gw_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        gateway_app_module, "record_webhook_delivery", AsyncMock(return_value=False)
    )
    body = json.dumps({"action": "opened"}).encode()
    resp = gw_client.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-GitHub-Delivery": "acc-dup-1",
            "X-GitHub-Event": "pull_request",
            "X-Hub-Signature-256": _sign(body),
        },
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "duplicate"
    gateway_app_module.app.state.redis.xadd.assert_not_awaited()


# ---------------------------------------------------------------------------
# Scenario 3: Draft PR and bot author silently ignored
# ---------------------------------------------------------------------------
def test_acc_03_draft_and_bot_ignored(
    gw_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        gateway_app_module, "record_webhook_delivery", AsyncMock(return_value=True)
    )
    draft_body = json.dumps(
        {
            "action": "opened",
            "sender": {"login": "alice", "type": "User"},
            "pull_request": {"number": 2, "draft": True},
        }
    ).encode()
    r1 = gw_client.post(
        "/webhooks/github",
        content=draft_body,
        headers={
            "X-GitHub-Delivery": "acc-draft",
            "X-GitHub-Event": "pull_request",
            "X-Hub-Signature-256": _sign(draft_body),
        },
    )
    assert r1.status_code == 200 and r1.json()["reason"] == "draft_pr"

    bot_body = json.dumps(
        {
            "action": "opened",
            "sender": {"login": "renovate[bot]", "type": "Bot"},
            "pull_request": {"number": 3, "draft": False},
        }
    ).encode()
    r2 = gw_client.post(
        "/webhooks/github",
        content=bot_body,
        headers={
            "X-GitHub-Delivery": "acc-bot",
            "X-GitHub-Event": "pull_request",
            "X-Hub-Signature-256": _sign(bot_body),
        },
    )
    assert r2.status_code == 200 and r2.json()["reason"] == "bot_author"


# ---------------------------------------------------------------------------
# Scenario 4: Global & repo pause flags respected
# ---------------------------------------------------------------------------
def test_acc_04_global_and_repo_pause(
    gw_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        gateway_app_module, "record_webhook_delivery", AsyncMock(return_value=True)
    )
    gateway_app_module.app.state.redis.get = AsyncMock(return_value=b"true")
    body = json.dumps(
        {
            "action": "opened",
            "sender": {"login": "alice", "type": "User"},
            "repository": {"id": 10, "full_name": "a/b"},
            "pull_request": {"number": 4, "draft": False},
        }
    ).encode()
    r = gw_client.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-GitHub-Delivery": "acc-pause",
            "X-GitHub-Event": "pull_request",
            "X-Hub-Signature-256": _sign(body),
        },
    )
    assert r.status_code == 200 and r.json()["status"] == "paused"


# ---------------------------------------------------------------------------
# Scenario 5: Authorized command enqueued, unauthorized silently ignored
# ---------------------------------------------------------------------------
def test_acc_05_comment_command_permissions(
    gw_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        gateway_app_module, "record_webhook_delivery", AsyncMock(return_value=True)
    )
    checker = MagicMock()
    checker.has_write_or_admin = AsyncMock(side_effect=[False, True])
    gateway_app_module.app.dependency_overrides[
        gateway_app_module.get_permission_checker
    ] = lambda: checker

    payload = {
        "action": "created",
        "sender": {"login": "user", "type": "User"},
        "repository": {"id": 1, "full_name": "a/b"},
        "issue": {"number": 5, "pull_request": {"url": "https://..."}},
        "comment": {"body": "/review security"},
    }
    body = json.dumps(payload).encode()
    r_unauth = gw_client.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-GitHub-Delivery": "acc-cmd-1",
            "X-GitHub-Event": "issue_comment",
            "X-Hub-Signature-256": _sign(body),
        },
    )
    assert r_unauth.status_code == 200
    assert r_unauth.json()["reason"] == "unauthorized_commenter"

    r_auth = gw_client.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-GitHub-Delivery": "acc-cmd-2",
            "X-GitHub-Event": "issue_comment",
            "X-Hub-Signature-256": _sign(body),
        },
    )
    assert r_auth.status_code == 202


# ---------------------------------------------------------------------------
# Scenario 6: Docs-only PR skips code agents
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_acc_06_docs_only_skips_code_agents() -> None:
    plan = await build_review_plan(
        repo="a/b",
        head_sha="a" * 40,
        changed_files=[{"path": "docs/README.md", "diff": "+hello\n"}],
        settings=_orch_settings(),
    )
    assert plan["skip_review"] is True
    assert plan["agents"] == []


# ---------------------------------------------------------------------------
# Scenario 7: Invalid .reviewmesh.yml falls back to defaults + notice
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_acc_07_invalid_config_falls_back_with_notice() -> None:
    class _BadReader:
        async def read_file(self, *, repo: str, ref: str, path: str) -> str | None:
            return "version: 999\nunknown_field: true\n"

    plan = await build_review_plan(
        repo="a/b",
        head_sha="a" * 40,
        changed_files=[{"path": "app.py", "diff": "@@ -0,0 +1,1 @@\n+x=1\n"}],
        settings=_orch_settings(),
        repo_reader=_BadReader(),
    )
    assert plan["repo_config"]["version"] == 1
    assert any("Invalid .reviewmesh.yml" in n for n in plan["run_notices"])


# ---------------------------------------------------------------------------
# Scenario 8: Deterministic unidiff anchor verification drops bad lines
# ---------------------------------------------------------------------------
def test_acc_08_hallucinated_anchor_dropped() -> None:
    diff = reconstruct_unified_diff(
        changed_files=[{"path": "a.py", "diff": "@@ -0,0 +1,2 @@\n+a=1\n+b=2\n"}]
    )
    agg = aggregate_findings(
        raw_findings=[
            Finding(
                agent=AgentType.logic,
                file="a.py",
                line_start=2,
                line_end=2,
                severity=Severity.high,
                category="bug",
                confidence=0.9,
                title="Valid",
                explanation="Valid line.",
            ).model_dump(mode="json"),
            Finding(
                agent=AgentType.security,
                file="a.py",
                line_start=420,
                line_end=420,
                severity=Severity.critical,
                category="bad",
                confidence=0.95,
                title="Hallucinated",
                explanation="Bad line.",
            ).model_dump(mode="json"),
        ],
        unified_diff=diff,
    )
    assert len(agg.inline_findings) == 1
    assert agg.hallucinated_anchors_dropped == 1


# ---------------------------------------------------------------------------
# Scenario 9: Per-run & daily budget caps
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_acc_09_budgets_halt_run_and_pause_repo() -> None:
    res = check_run_budget(
        {"logic": {"tokens_used": 100, "cost_usd": 0.005}},
        _orch_settings(run_max_cost_usd=0.001),
    )
    assert res.exceeded is True

    session = MagicMock()
    r_sum = MagicMock()
    r_sum.scalar_one.return_value = 6.0
    r_repo = MagicMock()
    r_repo.first.return_value = MagicMock(daily_budget_usd=5.0, pause_state=False)
    session.execute = AsyncMock(side_effect=[MagicMock(), r_sum, r_repo, MagicMock()])
    notice = await record_run_usage_and_check_daily_cap(
        session,
        review_run_id=uuid4(),
        repository_id=1,
        total_tokens=100,
        total_cost_usd=1.0,
    )
    assert notice is not None and "paused automatically" in notice


# ---------------------------------------------------------------------------
# Scenario 10: Kill orchestrator mid-fan-out -> resumes without duplicates
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_acc_10_kill_orchestrator_mid_fanout_resumes_cleanly() -> None:
    saver = MemorySaver()
    run_id = uuid4()
    plan_calls = 0

    async def counting_plan(state):
        nonlocal plan_calls
        plan_calls += 1
        return {"plan": {"agents": ["logic", "security", "tests"]}, "status": "planned"}

    async def crashing_fanout(state):
        raise RuntimeError("Pod killed mid-fan-out")

    crashed_graph = build_review_graph(
        checkpointer=saver,
        node_overrides={"plan": counting_plan, "fan_out_reviewers": crashing_fanout},
    )
    job = {
        "delivery_id": "acc-crash",
        "installation_id": 1,
        "repo": "a/b",
        "repository_id": 1,
        "pr_number": 10,
        "head_sha": "a" * 40,
        "trace_id": "trace-acc-10",
    }
    with pytest.raises(RuntimeError):
        await run_or_resume_workflow(crashed_graph, job=job, run_id=run_id)

    async def noop_fanout(state):
        return await fan_out_reviewers_node(state)

    # Mock HttpAgentCaller inside graph module for resume
    original_caller = graph_module.HttpAgentCaller

    class _OkCaller:
        def __init__(self, _ep) -> None:
            pass

        async def analyze(self, *, agent_name: str, request: AgentTaskRequest):
            return AgentTaskResponse(
                task_id=request.task_id,
                agent=AgentType(agent_name),
                status=AgentStatus.completed,
                findings=[],
            )

    graph_module.HttpAgentCaller = _OkCaller  # type: ignore[misc]
    try:
        resumed_graph = build_review_graph(
            checkpointer=saver,
            node_overrides={"plan": counting_plan, "fan_out_reviewers": noop_fanout},
        )
        final = await run_or_resume_workflow(resumed_graph, job=job, run_id=run_id)
    finally:
        graph_module.HttpAgentCaller = original_caller  # type: ignore[misc]

    assert plan_calls == 1  # plan was NOT re-executed
    assert final["status"] == "completed"


# ---------------------------------------------------------------------------
# Scenario 11: Blocked LLM / Malformed JSON -> graceful degrade + notice
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_acc_11_blocked_llm_and_malformed_json_graceful_degradation() -> None:
    class _MixedCaller:
        async def analyze(
            self, *, agent_name: str, request: AgentTaskRequest
        ) -> AgentTaskResponse:
            if agent_name == "logic":
                raise ConnectionError("LLM endpoint blocked")
            if agent_name == "tests":
                return AgentTaskResponse.model_validate_json("<<<malformed json>>>")
            return AgentTaskResponse(
                task_id=request.task_id,
                agent=AgentType.security,
                status=AgentStatus.completed,
                findings=[
                    Finding(
                        agent=AgentType.security,
                        file="a.py",
                        line_start=1,
                        line_end=1,
                        severity=Severity.high,
                        category="sec",
                        confidence=0.9,
                        title="Real issue",
                        explanation="Surviving finding.",
                    )
                ],
            )

    async def _noop(*_args) -> None:
        return None

    results, notices = await execute_fan_out(
        run_id=uuid4(),
        repository_id=1,
        pr_number=11,
        head_sha="a" * 40,
        trace_id="t-11",
        plan={"agents": ["logic", "security", "tests"], "code_chunks": []},
        existing_results=None,
        settings=_orch_settings(),
        caller=_MixedCaller(),
        persist_fn=_noop,
    )
    assert len(results["security"]["findings"]) == 1
    assert len(notices) == 2


# ---------------------------------------------------------------------------
# Scenario 12: Analyzer deadline exceeded -> Job activeDeadlineSeconds=60 & notice
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_acc_12_analyzer_deadline_timeout_and_dlq() -> None:
    manifest = build_k8s_job_manifest(
        job_name="job-deadline",
        configmap_name="cm-deadline",
        analyzers=["semgrep"],
        settings=AnalysisSettings(
            sandbox_backend="kubernetes", sandbox_timeout_seconds=60
        ),
    )
    assert manifest["spec"]["activeDeadlineSeconds"] == 60

    class _SlowCaller:
        async def analyze(self, *, agent_name: str, request: AgentTaskRequest):
            await asyncio.sleep(2.0)
            return AgentTaskResponse(
                task_id=request.task_id,
                agent=AgentType(agent_name),
                status=AgentStatus.completed,
            )

    persisted: dict[str, AgentStatus] = {}

    async def _persist(_r, name, st, *_rest) -> None:
        persisted[name] = st

    _, notices = await execute_fan_out(
        run_id=uuid4(),
        repository_id=1,
        pr_number=12,
        head_sha="a" * 40,
        trace_id="t-12",
        plan={"agents": ["security"], "code_chunks": []},
        existing_results=None,
        settings=_orch_settings(agent_timeout_seconds=0.05),
        caller=_SlowCaller(),
        persist_fn=_persist,
    )
    assert persisted["security"] == AgentStatus.timed_out
    assert any("timed out" in n for n in notices)

    # Also verify DLQ after 3 unrecoverable failures
    mock_redis = MagicMock()
    mock_redis.hincrby = AsyncMock(side_effect=[1, 2, 3])
    mock_redis.xadd = AsyncMock(return_value=b"1-0")
    mock_redis.xack = AsyncMock(return_value=1)
    mock_redis.hdel = AsyncMock(return_value=1)

    async def fail_node(_s):
        raise RuntimeError("unrecoverable")

    fail_graph = build_review_graph(
        checkpointer=MemorySaver(), node_overrides={"fetch_context": fail_node}
    )
    fields = {b"data": json.dumps({"repository_id": 1, "pr_number": 12}).encode()}
    for _ in range(3):
        await process_message(
            mock_redis,
            fail_graph,
            _orch_settings(),
            message_id=b"1-0",
            fields=fields,
            get_run_fn=AsyncMock(return_value=uuid4()),
            mark_status_fn=AsyncMock(),
        )
    assert mock_redis.xadd.await_args is not None
    assert mock_redis.xadd.await_args.kwargs["name"] == "reviewmesh:dlq"
