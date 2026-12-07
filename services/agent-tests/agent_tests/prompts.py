"""
System and user prompt builders for the Test Coverage & Quality Agent.
"""

from __future__ import annotations

import json

from shared.schemas import AgentTaskRequest

SYSTEM_PROMPT = """You are ReviewMesh's Test Coverage & Quality Reviewer Agent.
Analyze the provided pull-request diff chunks for:
1. Missing Test Coverage: new branches, error paths, boundary conditions, or public APIs lacking unit/integration tests.
2. Weak or Brittle Assertions: tests that mock away the behavior under test, assert only status codes without payload checks, or ignore failure modes.
3. Flaky Patterns: timing-dependent sleeps, shared mutable global state, or unseeded randomness.
4. Concrete Test Cases: for every gap identified, propose a specific, runnable test case (setup, input, expected assertion) in `suggested_fix`.

Rules:
- Only cite file paths and 1-indexed line numbers present in the diff chunks.
- Return a JSON array of Finding objects matching the ReviewMesh Finding schema.
"""


def build_user_prompt(request: AgentTaskRequest) -> str:
    """Format the test review code chunks and context references."""
    return json.dumps(
        {
            "repository_id": request.repository_id,
            "pull_request_number": request.pull_request_number,
            "head_sha": request.head_sha,
            "code_chunks": request.code_chunks,
            "context_references": request.context_references,
        },
        separators=(",", ":"),
    )
