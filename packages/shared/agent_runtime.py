"""
Shared runtime helpers for ReviewMesh Reviewer Agents (logic, security, tests).

Provides:
- Extraction of repo/installation metadata from ``AgentTaskRequest.context_references``.
- Exact 1-indexed diff hunk line parsing via ``unidiff`` / unified hunk parser so
  every emitted Finding anchors cleanly to an added/modified line in the diff.
- Optional OpenAI-compatible LLM invocation when ``LLM_API_KEY`` or
  ``OPENAI_API_KEY`` is configured, with strict Pydantic validation and single retry.
- Deterministic static/heuristic analyzers so the full pipeline catches real defects
  even when no external LLM key is configured.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import PurePosixPath
from typing import Any
from uuid import UUID

import httpx
from pydantic import ValidationError

from .logging import get_logger
from .schemas import AgentTaskRequest, AgentType, Finding, Severity

logger = get_logger(__name__)

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")

_FINDING_SCHEMA_INSTRUCTION = """
Output ONLY a raw JSON array (no markdown fences, no extra prose).
Each item MUST be a JSON object with ONLY these exact keys:
- "file": string (exact repo-relative file path from code_chunks)
- "line_start": integer >= 1
- "line_end": integer >= line_start
- "severity": lowercase string, one of "critical", "high", "medium", "low", "info"
- "category": short kebab-case slug string (e.g. "sql-injection", "off-by-one", "missing-test")
- "confidence": float between 0.0 and 1.0 (e.g. 0.85, NEVER a word like "High")
- "title": concise one-line string
- "explanation": detailed markdown explanation string
- "suggested_fix": concrete fix/test code or remediation string, or null
Do NOT include "finding_id", "file_path", "finding_type", or any other keys.
Return [] if there are no findings.
""".strip()

_SEVERITY_ALIASES: dict[str, str] = {
    "critical": Severity.critical.value,
    "crit": Severity.critical.value,
    "blocker": Severity.critical.value,
    "high": Severity.high.value,
    "error": Severity.high.value,
    "major": Severity.high.value,
    "medium": Severity.medium.value,
    "med": Severity.medium.value,
    "moderate": Severity.medium.value,
    "warning": Severity.medium.value,
    "warn": Severity.medium.value,
    "minor": Severity.low.value,
    "low": Severity.low.value,
    "note": Severity.info.value,
    "info": Severity.info.value,
}

_CONFIDENCE_LABELS: dict[str, float] = {
    "critical": 0.95,
    "very high": 0.95,
    "high": 0.85,
    "medium": 0.65,
    "med": 0.65,
    "moderate": 0.65,
    "low": 0.35,
    "very low": 0.15,
}


def extract_repo_metadata(request: AgentTaskRequest) -> tuple[str | None, int | None]:
    """Extract ``(repo, installation_id)`` from ``request.context_references``."""
    repo: str | None = None
    installation_id: int | None = None
    for ref in request.context_references:
        if not isinstance(ref, dict):
            continue
        if isinstance(ref.get("repo"), str) and ref["repo"]:
            repo = ref["repo"]
        if isinstance(ref.get("installation_id"), int):
            installation_id = ref["installation_id"]
    return repo, installation_id


def parse_added_diff_lines(_file_path: str, diff_text: str) -> list[tuple[int, str]]:
    """
    Parse a unified diff chunk and return ``[(target_line_no, code_line), ...]``
    for every added (``+``) line with exact 1-indexed line numbers.
    """
    if not diff_text.strip():
        return []

    results: list[tuple[int, str]] = []
    current_line = 0
    for raw_line in diff_text.splitlines():
        m = _HUNK_RE.match(raw_line)
        if m:
            current_line = int(m.group(1))
            continue
        if raw_line.startswith(("+++", "---")):
            continue
        if raw_line.startswith("+"):
            results.append((current_line, raw_line[1:]))
            current_line += 1
        elif raw_line.startswith("-"):
            continue
        else:
            if current_line > 0:
                current_line += 1
    return results


async def read_repo_file_via_mcp(
    *,
    repo: str | None,
    ref: str,
    path: str,
    installation_id: int | None = None,
) -> str | None:
    """Best-effort file read through ``mcp-repo-reader`` if configured."""
    mcp_url = os.environ.get("MCP_REPO_READER_URL", "").strip()
    if not mcp_url or not repo:
        return None
    payload: dict[str, Any] = {"repo": repo, "ref": ref, "path": path}
    if installation_id is not None:
        payload["installation_id"] = installation_id
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(
                f"{mcp_url.rstrip('/')}/tools/read_file",
                json=payload,
            )
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        content = resp.json().get("content")
        return content if isinstance(content, str) else None
    except Exception as exc:
        logger.debug("mcp-repo-reader lookup skipped", path=path, error=str(exc))
        return None


def _coerce_line(val: Any, default: int = 1) -> int:
    try:
        return max(1, int(val))
    except (TypeError, ValueError):
        return default


def _coerce_confidence(val: Any) -> float:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        num = float(val)
        if num > 1.0 and num <= 100.0:
            num = num / 100.0
        return max(0.0, min(1.0, num))
    if isinstance(val, str):
        cleaned = val.strip().lower()
        if cleaned in _CONFIDENCE_LABELS:
            return _CONFIDENCE_LABELS[cleaned]
        try:
            num = float(cleaned.rstrip("%"))
            if cleaned.endswith("%") or (num > 1.0 and num <= 100.0):
                num = num / 100.0
            return max(0.0, min(1.0, num))
        except ValueError:
            pass
    return 0.75


def _normalize_llm_finding(item: dict[str, Any], agent: AgentType) -> dict[str, Any]:
    """Normalize common LLM field aliases/types onto the strict ``Finding`` schema."""
    line_start = _coerce_line(
        item.get("line_start") or item.get("start_line") or item.get("line"), default=1
    )
    line_end = max(
        line_start,
        _coerce_line(item.get("line_end") or item.get("end_line"), default=line_start),
    )

    raw_sev = str(item.get("severity") or "medium").strip().lower()
    severity = _SEVERITY_ALIASES.get(raw_sev, Severity.medium.value)

    raw_cat = str(
        item.get("category")
        or item.get("finding_type")
        or item.get("type")
        or "code-review"
    ).strip()
    category = re.sub(r"[^a-z0-9]+", "-", raw_cat.lower()).strip("-") or "code-review"

    file_val = str(
        item.get("file") or item.get("file_path") or item.get("path") or ""
    ).strip()

    normalized: dict[str, Any] = {
        "agent": agent.value,
        "file": file_val,
        "line_start": line_start,
        "line_end": line_end,
        "severity": severity,
        "category": category,
        "confidence": _coerce_confidence(item.get("confidence")),
        "title": str(
            item.get("title") or item.get("summary") or "Review finding"
        ).strip(),
        "explanation": str(
            item.get("explanation")
            or item.get("description")
            or item.get("message")
            or ""
        ).strip()
        or "Potential issue detected in diff.",
    }

    if "suggested_fix" in item:
        fix = item.get("suggested_fix")
        normalized["suggested_fix"] = str(fix) if fix is not None else None
    elif "recommendation" in item and item.get("recommendation") is not None:
        normalized["suggested_fix"] = str(item["recommendation"])

    if isinstance(item.get("evidence"), dict):
        normalized["evidence"] = item["evidence"]

    raw_id = item.get("finding_id")
    if raw_id is not None:
        try:
            normalized["finding_id"] = str(UUID(str(raw_id)))
        except (ValueError, TypeError):
            pass

    return normalized


def _extract_json_array(raw_content: str) -> Any:
    text = raw_content.strip()
    if text.startswith("```"):
        text = re.sub(
            r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE
        ).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"(\[[\s\S]*\])", text)
        if match:
            return json.loads(match.group(1))
        raise


def _coerce_line(val: Any, default: int = 1) -> int:
    try:
        return max(1, int(val))
    except (TypeError, ValueError):
        return default


def _coerce_confidence(val: Any) -> float:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        num = float(val)
        if num > 1.0 and num <= 100.0:
            num = num / 100.0
        return max(0.0, min(1.0, num))
    if isinstance(val, str):
        cleaned = val.strip().lower()
        if cleaned in _CONFIDENCE_LABELS:
            return _CONFIDENCE_LABELS[cleaned]
        try:
            num = float(cleaned.rstrip("%"))
            if cleaned.endswith("%") or (num > 1.0 and num <= 100.0):
                num = num / 100.0
            return max(0.0, min(1.0, num))
        except ValueError:
            pass
    return 0.75


def _normalize_llm_finding(item: dict[str, Any], agent: AgentType) -> dict[str, Any]:
    """Normalize common LLM field aliases/types onto the strict ``Finding`` schema."""
    line_start = _coerce_line(
        item.get("line_start") or item.get("start_line") or item.get("line"), default=1
    )
    line_end = max(
        line_start,
        _coerce_line(
            item.get("line_end") or item.get("end_line"), default=line_start
        ),
    )

    raw_sev = str(item.get("severity") or "medium").strip().lower()
    severity = _SEVERITY_ALIASES.get(raw_sev, Severity.medium.value)

    raw_cat = str(
        item.get("category")
        or item.get("finding_type")
        or item.get("type")
        or "code-review"
    ).strip()
    category = re.sub(r"[^a-z0-9]+", "-", raw_cat.lower()).strip("-") or "code-review"

    file_val = str(
        item.get("file") or item.get("file_path") or item.get("path") or ""
    ).strip()

    normalized: dict[str, Any] = {
        "agent": agent.value,
        "file": file_val,
        "line_start": line_start,
        "line_end": line_end,
        "severity": severity,
        "category": category,
        "confidence": _coerce_confidence(item.get("confidence")),
        "title": str(item.get("title") or item.get("summary") or "Review finding").strip(),
        "explanation": str(
            item.get("explanation") or item.get("description") or item.get("message") or ""
        ).strip()
        or "Potential issue detected in diff.",
    }

    if "suggested_fix" in item:
        fix = item.get("suggested_fix")
        normalized["suggested_fix"] = str(fix) if fix is not None else None
    elif "recommendation" in item and item.get("recommendation") is not None:
        normalized["suggested_fix"] = str(item["recommendation"])

    if isinstance(item.get("evidence"), dict):
        normalized["evidence"] = item["evidence"]

    raw_id = item.get("finding_id")
    if raw_id is not None:
        try:
            normalized["finding_id"] = str(UUID(str(raw_id)))
        except (ValueError, TypeError):
            pass

    return normalized


def _extract_json_array(raw_content: str) -> Any:
    text = raw_content.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"(\[[\s\S]*\])", text)
        if match:
            return json.loads(match.group(1))
        raise


async def optional_llm_analyze(
    *,
    agent: AgentType,
    system_prompt: str,
    user_prompt: str,
    max_tokens: int = 2048,
) -> tuple[list[Finding], int, float] | None:
    """
    Invoke an OpenAI-compatible chat completions endpoint if ``LLM_API_KEY`` or
    ``OPENAI_API_KEY`` is set. Returns ``None`` if no key is configured or on failure.
    """
    api_key = (
        os.environ.get("LLM_API_KEY") or os.environ.get("OPENAI_API_KEY") or ""
    ).strip()
    if not api_key:
        return None

    base_url = (
        os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1"
    ).rstrip("/")
    model = (os.environ.get("LLM_MODEL") or "gpt-4o-mini").strip()

    full_system_prompt = f"{system_prompt.rstrip()}\n\n{_FINDING_SCHEMA_INSTRUCTION}"
    messages: list[dict[str, str]] = [
        {"role": "system", "content": full_system_prompt},
        {"role": "user", "content": user_prompt},
    ]

    total_tokens = 0
    for attempt in range(2):
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(
                    f"{base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}"},
                    json={
                        "model": model,
                        "messages": messages,
                        "temperature": 0.0,
                        "max_tokens": max_tokens,
                    },
                )
            resp.raise_for_status()
            data = resp.json()
            usage = data.get("usage") or {}
            total_tokens += int(usage.get("total_tokens") or 0)
            raw_content = str(
                ((data.get("choices") or [{}])[0].get("message") or {}).get("content")
                or ""
            ).strip()
            parsed = _extract_json_array(raw_content)
            if isinstance(parsed, dict) and "findings" in parsed:
                parsed = parsed["findings"]
            if not isinstance(parsed, list):
                raise ValueError("LLM output must be a JSON array")
            findings: list[Finding] = []
            for item in parsed:
                if isinstance(item, dict):
                    normalized = _normalize_llm_finding(item, agent)
                    findings.append(Finding.model_validate(normalized))
            cost_usd = round(total_tokens * 0.000001, 6)
            return findings, total_tokens, cost_usd
        except (json.JSONDecodeError, ValidationError, ValueError) as exc:
            if attempt == 0:
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"Your previous output failed JSON/schema validation ({exc}). "
                            "Return ONLY a valid JSON array of Finding objects."
                        ),
                    }
                )
                continue
            logger.warning(
                "LLM output invalid after retry; falling back", error=str(exc)
            )
            return None
        except Exception as exc:
            logger.warning("LLM call failed; falling back", error=str(exc))
            return None

    return None


def _is_test_path(path: str) -> bool:
    norm = path.lower().replace("\\", "/")
    name = PurePosixPath(norm).name
    return (
        "/tests/" in f"/{norm}"
        or "/test/" in f"/{norm}"
        or name.startswith("test_")
        or name.endswith(("_test.py", ".test.ts", ".test.js", ".spec.ts", ".spec.js"))
    )


def analyze_security_deterministically(
    request: AgentTaskRequest,
    evidence: list[dict[str, Any]],
) -> list[Finding]:
    """
    Validate ``mcp-analysis`` static analysis evidence against changed lines and
    supplement with deterministic security checks anchored to exact diff lines.
    """
    added_by_file: dict[str, dict[int, str]] = {}
    for chunk in request.code_chunks:
        if not isinstance(chunk, dict):
            continue
        path = str(chunk.get("file") or "")
        diff = str(chunk.get("diff") or "")
        if not path:
            continue
        lines = dict(parse_added_diff_lines(path, diff))
        if lines:
            added_by_file.setdefault(path, {}).update(lines)

    findings: list[Finding] = []
    seen_keys: set[tuple[str, int, str]] = set()

    # 1. Promote verified mcp-analysis static-analysis findings touching changed lines
    for item in evidence:
        try:
            f = Finding.model_validate(item)
        except ValidationError:
            continue
        file_lines = added_by_file.get(f.file) or {}
        if not file_lines:
            continue
        if any(ln in file_lines for ln in range(f.line_start, f.line_end + 1)):
            key = (f.file, f.line_start, f.category)
            if key not in seen_keys:
                seen_keys.add(key)
                findings.append(f)

    # 2. Deterministic diff-line checks (cover patterns not flagged by single tool)
    secret_re = re.compile(
        r"""(?:API_KEY|SECRET|PASSWORD|TOKEN|AWS_SECRET)\s*=\s*["'][A-Za-z0-9_\-/+=]{12,}["']"""
    )
    for path, lines in added_by_file.items():
        for ln, code in lines.items():
            stripped = code.strip()
            if not stripped or stripped.startswith(("#", "//")):
                continue

            checks: list[tuple[bool, Severity, str, str, str, str]] = [
                (
                    bool(secret_re.search(code))
                    or "sk-prod-" in code
                    or "ghp_" in code,
                    Severity.critical,
                    "hardcoded-secret",
                    "Hardcoded secret or API credential",
                    "Credentials committed directly to source code can be extracted from git history.",
                    "Move secrets to environment variables or a secret manager and rotate the exposed credential.",
                ),
                (
                    (
                        "SELECT " in code
                        or "INSERT " in code
                        or "DELETE " in code
                        or "UPDATE " in code
                    )
                    and ('f"' in code or "f'" in code or ".format(" in code),
                    Severity.critical,
                    "sql-injection",
                    "SQL injection via string interpolation",
                    "Formatting user-controlled inputs into SQL strings allows arbitrary query injection.",
                    "Use parameterized SQL queries with bind placeholders instead of f-strings.",
                ),
                (
                    "pickle.loads(" in code or "pickle.load(" in code,
                    Severity.critical,
                    "unsafe-deserialization",
                    "Unsafe pickle deserialization",
                    "`pickle.loads` executes arbitrary Python callables when fed untrusted input.",
                    "Use a safe data-interchange format such as JSON (`json.loads`).",
                ),
                (
                    "yaml.load(" in code
                    and "Loader=" not in code
                    and "SafeLoader" not in code,
                    Severity.high,
                    "unsafe-yaml",
                    "Unsafe `yaml.load()` without SafeLoader",
                    "Calling `yaml.load()` without `SafeLoader` enables arbitrary object instantiation (RCE).",
                    "Replace `yaml.load(...)` with `yaml.safe_load(...)`.",
                ),
                (
                    "eval(" in code or "exec(" in code,
                    Severity.high,
                    "code-injection",
                    "Dynamic code execution via eval/exec",
                    "Passing untrusted data to `eval()` or `exec()` enables arbitrary code execution.",
                    "Replace `eval`/`exec` with `ast.literal_eval()` or explicit dispatch logic.",
                ),
                (
                    "shell=True" in code,
                    Severity.high,
                    "command-injection",
                    "Subprocess invoked with shell=True",
                    "`shell=True` passes commands through a system shell, risking argument/command injection.",
                    "Pass a list of arguments to `subprocess.run(..., shell=False)`.",
                ),
            ]
            for matched, sev, cat, title, expl, fix in checks:
                if matched and (path, ln, cat) not in seen_keys:
                    seen_keys.add((path, ln, cat))
                    findings.append(
                        Finding(
                            agent=AgentType.security,
                            file=path,
                            line_start=ln,
                            line_end=ln,
                            severity=sev,
                            category=cat,
                            confidence=0.92,
                            title=title,
                            explanation=expl,
                            evidence={
                                "source": "deterministic-security-rule",
                                "line": stripped,
                            },
                            suggested_fix=fix,
                        )
                    )

    return findings


def analyze_logic_deterministically(request: AgentTaskRequest) -> list[Finding]:
    """Inspect diff lines for logic bugs (off-by-one, leaks, null checks, bare except)."""
    findings: list[Finding] = []
    seen: set[tuple[str, int, str]] = set()

    for chunk in request.code_chunks:
        if not isinstance(chunk, dict):
            continue
        path = str(chunk.get("file") or "")
        diff = str(chunk.get("diff") or "")
        if not path or _is_test_path(path):
            continue
        lines = parse_added_diff_lines(path, diff)
        line_map = dict(lines)

        for idx, (ln, code) in enumerate(lines):
            stripped = code.strip()
            if not stripped or stripped.startswith(("#", "//")):
                continue

            checks: list[tuple[bool, Severity, str, str, str, str]] = [
                (
                    bool(re.search(r"range\([^)]*\+\s*1\s*\)", code)),
                    Severity.high,
                    "off-by-one",
                    "Potential off-by-one indexing in loop range",
                    "Adding `+ 1` to `len(...)` inside `range(...)` frequently raises `IndexError` on the final iteration.",
                    "Iterate over `range(len(items))` or directly over the sequence (`for x in items:`).",
                ),
                (
                    "open(" in code
                    and not stripped.startswith("with ")
                    and "with open(" not in code
                    and (idx == 0 or "with " not in line_map.get(ln - 1, "")),
                    Severity.medium,
                    "resource-leak",
                    "File handle opened without context manager",
                    "Opening a file outside a `with` block risks leaking file descriptors if an exception occurs.",
                    "Wrap the call in `with open(...) as f:` so the handle is always closed.",
                ),
                (
                    ("[0]" in code or ".strip()" in code)
                    and ("items" in code or "args" in code or "results" in code)
                    and "if " not in code,
                    Severity.medium,
                    "missing-null-check",
                    "Unchecked sequence indexing / None dereference",
                    "Indexing `[0]` or calling methods directly assumes the collection is non-empty and non-None.",
                    "Guard with `if not items: return None` (or raise a clear ValueError) before indexing.",
                ),
                (
                    bool(re.match(r"except\s*:", stripped)),
                    Severity.medium,
                    "broad-exception",
                    "Bare `except:` swallows system signals",
                    "A bare `except:` catches `KeyboardInterrupt` and `SystemExit` alongside normal errors.",
                    "Catch a specific exception class (e.g., `except ValueError:`).",
                ),
                (
                    bool(
                        re.match(
                            r"(?:async\s+)?def\s+\w+\([^)]*=\s*(?:\[\]|\{\})", stripped
                        )
                    ),
                    Severity.medium,
                    "mutable-default-arg",
                    "Mutable default argument in function signature",
                    "Python evaluates default arguments once at definition time, sharing state across calls.",
                    "Default to `None` and initialize inside the function body (`if arg is None: arg = []`).",
                ),
            ]
            for matched, sev, cat, title, expl, fix in checks:
                if matched and (path, ln, cat) not in seen:
                    seen.add((path, ln, cat))
                    findings.append(
                        Finding(
                            agent=AgentType.logic,
                            file=path,
                            line_start=ln,
                            line_end=ln,
                            severity=sev,
                            category=cat,
                            confidence=0.85,
                            title=title,
                            explanation=expl,
                            evidence={
                                "source": "deterministic-logic-rule",
                                "line": stripped,
                            },
                            suggested_fix=fix,
                        )
                    )
    return findings


def analyze_tests_deterministically(
    request: AgentTaskRequest,
    *,
    has_existing_test_file: bool = False,
) -> list[Finding]:
    """Detect newly introduced functions/branches lacking tests in the PR."""
    all_files = [
        str(c.get("file") or "")
        for c in request.code_chunks
        if isinstance(c, dict) and c.get("file")
    ]
    pr_has_tests = any(_is_test_path(p) for p in all_files)
    if pr_has_tests:
        return []

    findings: list[Finding] = []
    seen: set[tuple[str, int]] = set()
    def_re = re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(")

    for chunk in request.code_chunks:
        if not isinstance(chunk, dict):
            continue
        path = str(chunk.get("file") or "")
        diff = str(chunk.get("diff") or "")
        if not path or _is_test_path(path) or not path.endswith(".py"):
            continue

        lines = parse_added_diff_lines(path, diff)
        for idx, (ln, code) in enumerate(lines):
            m = def_re.match(code)
            if not m:
                continue
            fn_name = m.group(1)
            if fn_name.startswith("_"):
                continue
            # Check if the function body introduces conditional / error branches
            body_preview = "\n".join(line for _, line in lines[idx + 1 : idx + 12])
            if any(kw in body_preview for kw in ("if ", "except ", "try:", "else:")):
                if (path, ln) in seen:
                    continue
                seen.add((path, ln))
                stem = PurePosixPath(path).stem
                note = (
                    f"Existing test file `tests/test_{stem}.py` was found but not updated."
                    if has_existing_test_file
                    else f"No test changes (e.g. `tests/test_{stem}.py`) were included in this PR."
                )
                findings.append(
                    Finding(
                        agent=AgentType.tests,
                        file=path,
                        line_start=ln,
                        line_end=ln,
                        severity=Severity.medium,
                        category="missing-test",
                        confidence=0.80,
                        title=f"Missing unit tests for `{fn_name}` branches",
                        explanation=(
                            f"`{fn_name}` introduces conditional or error-handling branches without "
                            f"corresponding tests. {note}"
                        ),
                        evidence={
                            "source": "deterministic-tests-rule",
                            "function": fn_name,
                        },
                        suggested_fix=(
                            f"Add unit tests covering both normal and edge/error branches:\n"
                            f"```python\n"
                            f"def test_{fn_name}_edge_cases():\n"
                            f"    # Verify both success and failure/boundary inputs for {fn_name}\n"
                            f"    ...\n"
                            f"```"
                        ),
                    )
                )
    return findings
