"""
Fast offline evaluation smoke test on 4 seeded pull requests.

Runs deterministically without external LLM or network calls to verify the
rules-first planner, diff chunker, and aggregator end-to-end.
"""

from __future__ import annotations

import asyncio
import sys

from orchestrator.aggregator import aggregate_findings, reconstruct_unified_diff
from orchestrator.config import OrchestratorSettings
from orchestrator.planner import build_review_plan
from shared.schemas import AgentType, Finding, Severity


def _settings() -> OrchestratorSettings:
    return OrchestratorSettings(
        database_url="postgresql+psycopg://reviewmesh:reviewmesh@localhost:5432/reviewmesh",
        redis_url="redis://localhost:6379/0",
        json_logs=False,
    )


async def run_smoke_eval() -> None:
    cfg = _settings()

    # Seeded PR 1: Auth + SQL risk PR
    pr1_plan = await build_review_plan(
        repo="acme/backend",
        head_sha="1" * 40,
        changed_files=[
            {
                "path": "src/auth/verify.py",
                "diff": "@@ -0,0 +1,2 @@\n+def check(t):\n+    return hmac.compare_digest(t, 'x')\n",
            },
            {
                "path": "db/queries.sql",
                "diff": "@@ -0,0 +1,1 @@\n+SELECT * FROM users WHERE id = 1;\n",
            },
        ],
        settings=cfg,
    )
    assert pr1_plan["skip_review"] is False
    assert set(pr1_plan["risk_areas"]) == {"auth", "sql"}
    assert set(pr1_plan["agents"]) == {"logic", "security", "tests"}

    # Seeded PR 2: Docs-only PR
    pr2_plan = await build_review_plan(
        repo="acme/backend",
        head_sha="2" * 40,
        changed_files=[
            {"path": "README.md", "diff": "+Updated docs\n"},
            {"path": "docs/arch.mdx", "diff": "+New diagram\n"},
        ],
        settings=cfg,
    )
    assert pr2_plan["skip_review"] is True
    assert pr2_plan["skip_reason"] == "docs_only"

    # Seeded PR 3: Hallucinated line anchor caught and dropped by aggregator
    pr3_files = [
        {
            "path": "src/api.py",
            "diff": "@@ -0,0 +1,2 @@\n+def handler():\n+    return 200\n",
        }
    ]
    pr3_diff = reconstruct_unified_diff(changed_files=pr3_files)
    pr3_agg = aggregate_findings(
        raw_findings=[
            Finding(
                agent=AgentType.logic,
                file="src/api.py",
                line_start=2,
                line_end=2,
                severity=Severity.high,
                category="logic-bug",
                confidence=0.9,
                title="Valid anchored finding",
                explanation="Anchored to line 2.",
            ).model_dump(mode="json"),
            Finding(
                agent=AgentType.security,
                file="src/api.py",
                line_start=500,
                line_end=505,
                severity=Severity.critical,
                category="hallucination",
                confidence=0.95,
                title="Hallucinated line",
                explanation="Line 500 is not in diff.",
            ).model_dump(mode="json"),
        ],
        unified_diff=pr3_diff,
    )
    assert len(pr3_agg.inline_findings) == 1
    assert pr3_agg.hallucinated_anchors_dropped == 1

    # Seeded PR 4: Ignored build artifacts + lockfile filtered out
    pr4_plan = await build_review_plan(
        repo="acme/backend",
        head_sha="4" * 40,
        changed_files=[
            {"path": "dist/app.min.js", "diff": "+minified\n"},
            {"path": "uv.lock", "diff": "+lock\n"},
            {"path": "src/main.py", "diff": "@@ -0,0 +1,1 @@\n+print(1)\n"},
        ],
        settings=cfg,
    )
    assert pr4_plan["skip_review"] is False
    assert set(pr4_plan["ignored_files"]) == {"dist/app.min.js", "uv.lock"}
    assert pr4_plan["selected_files"] == ["src/main.py"]

    print("Offline smoke evaluation PASSED (4/4 seeded PRs).")


if __name__ == "__main__":
    try:
        asyncio.run(run_smoke_eval())
    except AssertionError as exc:
        print(f"Offline smoke evaluation FAILED: {exc}", file=sys.stderr)
        sys.exit(1)
