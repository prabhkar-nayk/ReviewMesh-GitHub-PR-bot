"""Unit and crash-recovery tests for the ReviewMesh Orchestrator."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from langgraph.checkpoint.memory import MemorySaver
from orchestrator.config import OrchestratorSettings
from orchestrator.consumer import claim_stale_messages, process_message
from orchestrator.graph import build_review_graph, fan_out_reviewers_node
from orchestrator.recovery import run_or_resume_workflow, to_psycopg_conn_string
from shared.schemas import RunStatus


def _settings() -> OrchestratorSettings:
    return OrchestratorSettings(
        database_url="postgresql+psycopg://reviewmesh:reviewmesh@localhost:5432/reviewmesh",
        redis_url="redis://localhost:6379/0",
        consumer_name="test-worker-1",
        max_retries=3,
        json_logs=False,
    )


def _sample_job() -> dict:
    return {
        "delivery_id": "deliv-123",
        "installation_id": 100,
        "repo": "acme/api",
        "repository_id": 200,
        "pr_number": 42,
        "head_sha": "a" * 40,
        "trace_id": "trace-abc",
        "action": "opened",
    }


def test_to_psycopg_conn_string_with_schema() -> None:
    dsn = to_psycopg_conn_string(
        "postgresql+psycopg://u:p@localhost:5432/db", schema="langgraph"
    )
    assert dsn.startswith("postgresql://u:p@localhost:5432/db?")
    assert "search_path%3Dlanggraph%2Cpublic" in dsn


@pytest.mark.asyncio
async def test_graph_runs_all_five_nodes_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from orchestrator import graph as graph_module
    from shared.schemas import AgentStatus, AgentTaskResponse, AgentType

    class _FakeHttpAgentCaller:
        def __init__(self, _endpoints) -> None:
            pass

        async def analyze(self, *, agent_name: str, request) -> AgentTaskResponse:
            return AgentTaskResponse(
                task_id=request.task_id,
                agent=AgentType(agent_name),
                status=AgentStatus.completed,
                findings=[],
            )

    monkeypatch.setattr(graph_module, "HttpAgentCaller", _FakeHttpAgentCaller)

    saver = MemorySaver()

    async def fake_fetch(state):
        return {
            "context": {
                "repo": state["repo"],
                "changed_files": [
                    {
                        "path": "src/service.py",
                        "diff": "@@ -1,1 +1,2 @@\n def f():\n+    return 1\n",
                    }
                ],
            },
            "status": "context_fetched",
        }

    graph = build_review_graph(
        checkpointer=saver,
        node_overrides={"fetch_context": fake_fetch},
    )
    run_id = uuid4()

    final_state = await run_or_resume_workflow(graph, job=_sample_job(), run_id=run_id)
    assert final_state["status"] == "completed"
    assert set(final_state["agent_results"].keys()) == {"logic", "security", "tests"}


@pytest.mark.asyncio
async def test_crash_recovery_resumes_from_last_completed_node() -> None:
    saver = MemorySaver()
    run_id = uuid4()
    call_counts = {
        "fetch_context": 0,
        "plan": 0,
        "fan_out_reviewers": 0,
        "aggregate": 0,
        "post": 0,
    }

    async def counting_fetch(state):
        call_counts["fetch_context"] += 1
        return {"context": {"ok": True}, "status": "context_fetched"}

    async def counting_plan(state):
        call_counts["plan"] += 1
        return {"plan": {"agents": ["logic", "security", "tests"]}, "status": "planned"}

    async def crashing_fan_out(state):
        call_counts["fan_out_reviewers"] += 1
        raise RuntimeError("Simulated pod SIGKILL mid-run")

    crashing_graph = build_review_graph(
        checkpointer=saver,
        node_overrides={
            "fetch_context": counting_fetch,
            "plan": counting_plan,
            "fan_out_reviewers": crashing_fan_out,
        },
    )

    with pytest.raises(RuntimeError, match="Simulated pod SIGKILL"):
        await run_or_resume_workflow(crashing_graph, job=_sample_job(), run_id=run_id)

    assert call_counts["fetch_context"] == 1
    assert call_counts["plan"] == 1
    assert call_counts["fan_out_reviewers"] == 1

    # New worker boots with the same checkpointer and resumes using thread_id=str(run_id)
    async def recovered_fan_out(state):
        call_counts["fan_out_reviewers"] += 1
        return await fan_out_reviewers_node(state)

    async def counting_aggregate(state):
        call_counts["aggregate"] += 1
        return {"aggregated_findings": [], "status": "aggregated"}

    async def counting_post(state):
        call_counts["post"] += 1
        return {"posted_comment_ids": [], "status": "completed"}

    resumed_graph = build_review_graph(
        checkpointer=saver,
        node_overrides={
            "fetch_context": counting_fetch,
            "plan": counting_plan,
            "fan_out_reviewers": recovered_fan_out,
            "aggregate": counting_aggregate,
            "post": counting_post,
        },
    )

    final_state = await run_or_resume_workflow(
        resumed_graph, job=_sample_job(), run_id=run_id
    )
    assert final_state["status"] == "completed"
    # Completed nodes were NOT re-run after crash
    assert call_counts["fetch_context"] == 1
    assert call_counts["plan"] == 1
    # Crashed node and downstream nodes completed
    assert call_counts["fan_out_reviewers"] == 2
    assert call_counts["aggregate"] == 1
    assert call_counts["post"] == 1


@pytest.mark.asyncio
async def test_xautoclaim_reclaims_and_acknowledges_stale_message() -> None:
    saver = MemorySaver()
    graph = build_review_graph(checkpointer=saver)
    settings = _settings()
    run_id = uuid4()

    mock_redis = MagicMock()
    fields = {b"data": json.dumps(_sample_job()).encode("utf-8")}
    mock_redis.xautoclaim = AsyncMock(
        return_value=(b"0-0", [(b"1700000000001-0", fields)], [])
    )
    mock_redis.xack = AsyncMock(return_value=1)
    mock_redis.hdel = AsyncMock(return_value=1)

    statuses: list[RunStatus] = []

    async def _fake_get_run(_job):
        return run_id

    async def _fake_mark_status(_run_id, status):
        statuses.append(status)

    claimed = await claim_stale_messages(
        mock_redis,
        graph,
        settings,
        get_run_fn=_fake_get_run,
        mark_status_fn=_fake_mark_status,
    )
    assert claimed == 1
    assert statuses == [RunStatus.completed]
    mock_redis.xack.assert_awaited_once_with(
        "reviewmesh:jobs", "reviewmesh:orchestrators", "1700000000001-0"
    )


@pytest.mark.asyncio
async def test_moves_message_to_dlq_after_three_failures() -> None:
    settings = _settings()
    run_id = uuid4()

    async def always_fail(_state):
        raise ValueError("unrecoverable error")

    graph = build_review_graph(
        checkpointer=MemorySaver(),
        node_overrides={"fetch_context": always_fail},
    )

    retry_counter = {"count": 0}

    async def _fake_hincrby(_key, _field, amount):
        retry_counter["count"] += amount
        return retry_counter["count"]

    mock_redis = MagicMock()
    mock_redis.hincrby = AsyncMock(side_effect=_fake_hincrby)
    mock_redis.xadd = AsyncMock(return_value=b"1700000000999-0")
    mock_redis.xack = AsyncMock(return_value=1)
    mock_redis.hdel = AsyncMock(return_value=1)

    statuses: list[RunStatus] = []

    async def _fake_get_run(_job):
        return run_id

    async def _fake_mark_status(_run_id, status):
        statuses.append(status)

    fields = {b"data": json.dumps(_sample_job()).encode("utf-8")}

    # Attempts 1 and 2: should NOT move to DLQ or XACK yet
    assert (
        await process_message(
            mock_redis,
            graph,
            settings,
            message_id=b"1700000000002-0",
            fields=fields,
            get_run_fn=_fake_get_run,
            mark_status_fn=_fake_mark_status,
        )
        is False
    )
    assert (
        await process_message(
            mock_redis,
            graph,
            settings,
            message_id=b"1700000000002-0",
            fields=fields,
            get_run_fn=_fake_get_run,
            mark_status_fn=_fake_mark_status,
        )
        is False
    )
    mock_redis.xadd.assert_not_awaited()
    mock_redis.xack.assert_not_awaited()

    # Attempt 3: reaches max_retries=3 -> move to reviewmesh:dlq + XACK original
    assert (
        await process_message(
            mock_redis,
            graph,
            settings,
            message_id=b"1700000000002-0",
            fields=fields,
            get_run_fn=_fake_get_run,
            mark_status_fn=_fake_mark_status,
        )
        is False
    )
    mock_redis.xadd.assert_awaited_once()
    assert mock_redis.xadd.await_args is not None
    assert mock_redis.xadd.await_args.kwargs["name"] == "reviewmesh:dlq"
    mock_redis.xack.assert_awaited_once_with(
        "reviewmesh:jobs", "reviewmesh:orchestrators", "1700000000002-0"
    )
    mock_redis.hdel.assert_awaited_once_with("reviewmesh:retries", "1700000000002-0")
    assert statuses == [RunStatus.failed]


@pytest.mark.asyncio
async def test_consume_loop_handles_redis_stream_timeouts_at_debug(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from orchestrator import consumer as consumer_module
    from orchestrator.consumer import consume_loop
    from redis.exceptions import TimeoutError as RedisTimeoutError

    stop_event = asyncio.Event()
    calls = 0

    async def fake_xreadgroup(**_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RedisTimeoutError("Timeout reading from redis:6379")
        stop_event.set()
        raise TimeoutError("timed out")

    mock_redis = MagicMock()
    mock_redis.xreadgroup = AsyncMock(side_effect=fake_xreadgroup)

    debug_messages: list[str] = []
    error_messages: list[str] = []

    def fake_debug(msg: str, **_kwargs) -> None:
        debug_messages.append(msg)

    def fake_error(msg: str, **_kwargs) -> None:
        error_messages.append(msg)

    monkeypatch.setattr(consumer_module.logger, "debug", fake_debug)
    monkeypatch.setattr(consumer_module.logger, "error", fake_error)

    await consume_loop(
        mock_redis, graph=MagicMock(), settings=_settings(), stop_event=stop_event
    )

    assert debug_messages == ["No messages available", "No messages available"]
    assert error_messages == []


@pytest.mark.asyncio
async def test_get_or_create_review_run_registers_installation_and_repo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from orchestrator import recovery as recovery_module

    registered: list[dict] = []

    async def fake_ensure(_session, **kwargs):
        registered.append(kwargs)
        return int(kwargs["installation_id"] or 0)

    monkeypatch.setattr(
        recovery_module, "ensure_installation_and_repository", fake_ensure
    )

    scalar_result = MagicMock()
    scalar_result.scalar_one_or_none.return_value = None
    mock_session = AsyncMock()
    mock_session.execute = AsyncMock(return_value=scalar_result)
    mock_session.add = MagicMock()
    mock_session.flush = AsyncMock()

    run_id = await recovery_module.get_or_create_review_run(mock_session, _sample_job())

    assert run_id is not None
    assert registered == [
        {
            "repository_id": 200,
            "repository_name": "acme/api",
            "installation_id": 100,
            "account_name": None,
        }
    ]
    mock_session.add.assert_called_once()
    mock_session.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_fetch_context_and_post_wire_github_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from orchestrator import graph as graph_module

    class _FakeGitHubClient:
        is_configured = True

        async def get_pull_request_files(
            self, *, repo: str, pr_number: int, installation_id=None
        ):
            assert repo == "acme/api"
            assert pr_number == 42
            assert installation_id == 100
            return [
                {
                    "path": "app/bad.py",
                    "diff": "@@ -0,0 +1,2 @@\n+API_KEY = 'sk-prod-1234567890abcdef'\n+x = yaml.load(data)\n",
                }
            ]

        async def create_pull_request_review(self, **kwargs):
            assert kwargs["repo"] == "acme/api"
            assert kwargs["pr_number"] == 42
            assert len(kwargs["comments"]) == 1
            return {"posted": True, "review_id": 999, "comment_ids": [1001]}

    monkeypatch.setattr(graph_module, "get_github_client", lambda: _FakeGitHubClient())

    fetched = await graph_module.fetch_context_node(
        {
            "run_id": str(uuid4()),
            "repo": "acme/api",
            "pr_number": 42,
            "head_sha": "a" * 40,
            "installation_id": 100,
        }
    )
    assert len(fetched["context"]["changed_files"]) == 1

    posted = await graph_module.post_node(
        {
            "run_id": str(uuid4()),
            "repo": "acme/api",
            "pr_number": 42,
            "head_sha": "a" * 40,
            "installation_id": 100,
            "plan": {"skip_review": False},
            "inline_findings": [
                {
                    "agent": "security",
                    "file": "app/bad.py",
                    "line_start": 1,
                    "line_end": 1,
                    "severity": "critical",
                    "title": "Hardcoded key",
                    "explanation": "Remove key",
                }
            ],
            "summary_findings": [],
            "aggregated_findings": [{}],
        }
    )
    assert posted["posted_comment_ids"] == [1001]
    assert posted["status"] == "completed"
