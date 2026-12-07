"""Unit tests for shared agent_runtime LLM normalization and prompt formatting."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from shared import agent_runtime
from shared.schemas import AgentType, Severity


def test_normalize_llm_finding_handles_cohere_aliases_and_types() -> None:
    raw = {
        "finding_id": "1",
        "file_path": "script1.py",
        "line_start": 4,
        "line_end": 2,
        "severity": "Medium",
        "confidence": "High",
        "finding_type": "Security Risk",
        "title": "Hardcoded key",
        "explanation": "Move secret to env.",
        "extra_junk": "should-be-stripped",
    }
    normalized = agent_runtime._normalize_llm_finding(raw, AgentType.tests)
    assert normalized["file"] == "script1.py"
    assert normalized["line_start"] == 4
    assert normalized["line_end"] == 4
    assert normalized["severity"] == Severity.medium.value
    assert normalized["confidence"] == 0.85
    assert normalized["category"] == "security-risk"
    assert "finding_id" not in normalized
    assert "extra_junk" not in normalized

    finding = agent_runtime.Finding.model_validate(normalized)
    assert finding.agent == AgentType.tests


@pytest.mark.asyncio
async def test_optional_llm_analyze_parses_normalized_cohere_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_API_KEY", "test-cohere-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.cohere.ai/compatibility/v1")
    monkeypatch.setenv("LLM_MODEL", "command-r7b-12-2024")

    cohere_payload = [
        {
            "finding_id": "1",
            "file_path": "script1.py",
            "line": 10,
            "severity": "Medium",
            "confidence": "High",
            "finding_type": "Missing Test",
            "title": "Untested error branch",
            "explanation": "Add a unit test for ValueError.",
        }
    ]
    fake_resp = MagicMock()
    fake_resp.raise_for_status = MagicMock()
    fake_resp.json.return_value = {
        "usage": {"total_tokens": 120},
        "choices": [
            {"message": {"content": f"```json\n{json.dumps(cohere_payload)}\n```"}}
        ],
    }

    fake_client = MagicMock()
    fake_client.__aenter__ = AsyncMock(return_value=fake_client)
    fake_client.__aexit__ = AsyncMock(return_value=False)
    fake_client.post = AsyncMock(return_value=fake_resp)

    monkeypatch.setattr(agent_runtime.httpx, "AsyncClient", lambda **_kw: fake_client)

    res = await agent_runtime.optional_llm_analyze(
        agent=AgentType.tests,
        system_prompt="Review tests.",
        user_prompt="{}",
    )
    assert res is not None
    findings, tokens, _cost = res
    assert tokens == 120
    assert len(findings) == 1
    assert findings[0].file == "script1.py"
    assert findings[0].line_start == 10
    assert findings[0].severity == Severity.medium
    assert findings[0].confidence == 0.85
    assert findings[0].category == "missing-test"
