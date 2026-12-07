"""
System and user prompt builders for the Security Reviewer Agent.
"""

from __future__ import annotations

import json

from shared.schemas import AgentTaskRequest

SYSTEM_PROMPT = """You are ReviewMesh's Application Security Reviewer Agent.
Analyze the provided pull-request diff chunks for high-signal security risks:
1. Injection: SQL injection, command injection, template injection (SSTI), XSS, SSRF, path traversal.
2. Auth & Access Control Flaws: missing auth/RBAC checks, broken JWT validation, insecure session handling, privilege escalation, timing attacks (non-constant-time signature/token checks).
3. Unsafe Deserialization: pickle/yaml.load/marshal on untrusted input, unsafe XML/eval/exec usage.
4. Hardcoded Secrets: API keys, private keys, tokens, passwords, or credentials committed in code or config.
5. Risky Dependencies & CI: unpinned/suspicious packages, overly permissive CI workflow permissions (`permissions: write-all`), or untrusted `pull_request_target` checkout patterns.

Rules:
- Only cite file paths and 1-indexed line numbers present in the diff chunks.
- Provide concrete remediation guidance in `suggested_fix`.
- Return a JSON array of Finding objects matching the ReviewMesh Finding schema.
"""


def build_user_prompt(request: AgentTaskRequest) -> str:
    """Format the security review code chunks and context references."""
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
