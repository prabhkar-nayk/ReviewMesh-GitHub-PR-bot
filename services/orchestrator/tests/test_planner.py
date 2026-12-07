"""Unit tests for the Rules-First Planner & Diff Chunker."""

from __future__ import annotations

from uuid import uuid4

import pytest
from langgraph.checkpoint.memory import MemorySaver
from orchestrator.config import OrchestratorSettings
from orchestrator.graph import build_review_graph
from orchestrator.planner import build_review_plan, chunk_file_diff, detect_risk_areas
from orchestrator.recovery import run_or_resume_workflow


class _FakeRepoReader:
    def __init__(self, files: dict[str, str]) -> None:
        self._files = files

    async def read_file(self, *, repo: str, ref: str, path: str) -> str | None:
        return self._files.get(path)


class _FakeRoutingLLM:
    def __init__(self, agents: list[str]) -> None:
        self._agents = agents
        self.called = False

    async def select_agents(
        self, *, file_paths: list[str], available_agents: list[str]
    ) -> list[str]:
        self.called = True
        return self._agents


def _settings(**overrides) -> OrchestratorSettings:
    return OrchestratorSettings(
        database_url="postgresql+psycopg://reviewmesh:reviewmesh@localhost:5432/reviewmesh",
        redis_url="redis://localhost:6379/0",
        json_logs=False,
        **overrides,
    )


@pytest.mark.asyncio
async def test_invalid_reviewmesh_yml_falls_back_to_defaults_with_notice() -> None:
    reader = _FakeRepoReader({".reviewmesh.yml": "version: [unclosed"})
    plan = await build_review_plan(
        repo="acme/api",
        head_sha="a" * 40,
        changed_files=[{"path": "app/main.py", "diff": "@@ -1 +1 @@\n+x = 1\n"}],
        settings=_settings(),
        repo_reader=reader,
    )
    assert plan["skip_review"] is False
    assert plan["repo_config"]["version"] == 1
    assert any("Invalid .reviewmesh.yml" in n for n in plan["run_notices"])


@pytest.mark.asyncio
async def test_ignores_dist_vendor_lock_and_skips_docs_only() -> None:
    plan = await build_review_plan(
        repo="acme/api",
        head_sha="a" * 40,
        changed_files=[
            {"path": "dist/bundle.js", "diff": "+console.log(1)\n"},
            {"path": "vendor/lib/foo.py", "diff": "+x=1\n"},
            {"path": "uv.lock", "diff": "+pkg==1.0\n"},
            {"path": "README.md", "diff": "+# Docs\n"},
            {"path": "docs/guide.mdx", "diff": "+hello\n"},
        ],
        settings=_settings(),
    )
    assert plan["skip_review"] is True
    assert plan["skip_reason"] == "docs_only"
    assert plan["agents"] == []
    assert set(plan["ignored_files"]) == {
        "dist/bundle.js",
        "vendor/lib/foo.py",
        "uv.lock",
    }


@pytest.mark.asyncio
async def test_risk_detection_prioritizes_risky_files_and_caps_scope() -> None:
    llm = _FakeRoutingLLM(["logic"])
    plan = await build_review_plan(
        repo="acme/api",
        head_sha="a" * 40,
        changed_files=[
            {"path": "src/helpers.py", "diff": "@@ -1 +1 @@\n+a = 1\n"},
            {
                "path": "src/auth/jwt_verify.py",
                "diff": "@@ -1 +1 @@\n+hmac.compare_digest(a, b)\n",
            },
            {
                "path": "db/migrations/001.sql",
                "diff": "@@ -1 +1 @@\n+SELECT * FROM users;\n",
            },
            {"path": ".github/workflows/ci.yml", "diff": "@@ -1 +1 @@\n+run: pytest\n"},
        ],
        settings=_settings(planner_max_files=2),
        routing_llm=llm,
    )
    assert plan["skip_review"] is False
    assert llm.called is False  # deterministic rules matched, no LLM call
    # Auth (100) and SQL (90) prioritized over helpers (0) and CI (75)
    assert plan["selected_files"] == ["src/auth/jwt_verify.py", "db/migrations/001.sql"]
    assert len(plan["dropped_files"]) == 2
    assert set(plan["risk_areas"]) == {"auth", "sql"}
    assert "security" in plan["agent_budgets"]
    assert (
        plan["agent_budgets"]["security"]["token_budget"]
        > plan["agent_budgets"]["logic"]["token_budget"]
    )


def test_chunk_file_diff_splits_hunks_to_fit_token_budget() -> None:
    hunk_a = "@@ -1,3 +1,3 @@\n+" + ("a" * 400)
    hunk_b = "@@ -20,3 +20,3 @@\n+" + ("b" * 400)
    diff = f"{hunk_a}\n{hunk_b}\n"

    chunks = chunk_file_diff(
        path="src/big.py",
        diff_text=diff,
        risk_tags=["auth"],
        max_chunk_tokens=120,
    )
    assert len(chunks) == 2
    assert chunks[0]["file"] == "src/big.py"
    assert chunks[0]["risk_tags"] == ["auth"]


@pytest.mark.asyncio
async def test_ambiguous_files_invoke_routing_llm() -> None:
    llm = _FakeRoutingLLM(["security"])
    plan = await build_review_plan(
        repo="acme/api",
        head_sha="a" * 40,
        changed_files=[{"path": "infra/custom.tf", "diff": "@@ -1 +1 @@\n+x = 1\n"}],
        settings=_settings(),
        routing_llm=llm,
    )
    assert llm.called is True
    assert plan["agents"] == ["security"]


@pytest.mark.asyncio
async def test_graph_skips_agents_and_posts_summary_on_docs_only_pr() -> None:
    saver = MemorySaver()
    fan_out_calls: list[str] = []

    async def fake_fetch(state):
        return {
            "context": {
                "repo": state["repo"],
                "changed_files": [{"path": "README.md", "diff": "+update\n"}],
            },
            "status": "context_fetched",
        }

    async def fail_if_called(state):
        fan_out_calls.append("called")
        return {}

    graph = build_review_graph(
        checkpointer=saver,
        node_overrides={
            "fetch_context": fake_fetch,
            "fan_out_reviewers": fail_if_called,
        },
    )
    final = await run_or_resume_workflow(
        graph,
        job={
            "delivery_id": "d1",
            "installation_id": 1,
            "repo": "acme/api",
            "repository_id": 1,
            "pr_number": 5,
            "head_sha": "a" * 40,
            "trace_id": "t-docs",
        },
        run_id=uuid4(),
    )
    assert fan_out_calls == []
    assert final["plan"]["skip_review"] is True
    assert final["status"] == "completed"


def test_detect_risk_areas_identifies_all_four_categories() -> None:
    assert detect_risk_areas("auth/login.py", "")[0] == ["auth"]
    assert detect_risk_areas("app/repo.py", "cursor.execute(q)")[0] == ["sql"]
    assert detect_risk_areas("pyproject.toml", "")[0] == ["dependencies"]
    assert detect_risk_areas(".github/workflows/test.yml", "")[0] == ["ci_yaml"]
