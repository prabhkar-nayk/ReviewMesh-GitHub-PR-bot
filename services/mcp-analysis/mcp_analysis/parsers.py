"""
Parsers converting raw JSON outputs from Semgrep, Bandit, Ruff, ESLint, and
Gitleaks into ReviewMesh ``shared.schemas.Finding`` objects.

Returned findings carry ``state=None`` and ``evidence["source"]="static-analysis"``
so downstream agents treat them as evidence, not automatic verdicts.
"""

from __future__ import annotations

import re
from typing import Any

from shared.schemas import AgentType, Finding, Severity

_SANDBOX_PREFIX_RE = re.compile(r"^/(?:workspace|sandbox/run-[a-f0-9]+)/")


def _normalize_path(raw_path: str, workspace_prefix: str = "/workspace/") -> str:
    path = raw_path.replace("\\", "/")
    path = _SANDBOX_PREFIX_RE.sub("", path)
    path = path.removeprefix(workspace_prefix)
    return path.lstrip("/") or "unknown"


def _clamp_lines(start: Any, end: Any) -> tuple[int, int]:
    try:
        s = max(1, int(start or 1))
    except (TypeError, ValueError):
        s = 1
    try:
        e = max(s, int(end or s))
    except (TypeError, ValueError):
        e = s
    return s, e


def _map_severity(raw: str | None, default: Severity = Severity.medium) -> Severity:
    val = (raw or "").strip().upper()
    if val in {"CRITICAL"}:
        return Severity.critical
    if val in {"ERROR", "HIGH"}:
        return Severity.high
    if val in {"WARNING", "WARN", "MEDIUM"}:
        return Severity.medium
    if val in {"INFO", "LOW", "NOTE"}:
        return Severity.low
    return default


def parse_semgrep(results: list[dict[str, Any]]) -> list[Finding]:
    findings: list[Finding] = []
    for item in results:
        extra = item.get("extra") or {}
        start_obj = item.get("start") or {}
        end_obj = item.get("end") or {}
        line_start, line_end = _clamp_lines(start_obj.get("line"), end_obj.get("line"))
        rule_id = str(item.get("check_id") or "semgrep-rule")
        message = str(extra.get("message") or rule_id)
        findings.append(
            Finding(
                agent=AgentType.security,
                file=_normalize_path(str(item.get("path") or "unknown")),
                line_start=line_start,
                line_end=line_end,
                severity=_map_severity(extra.get("severity"), Severity.medium),
                category=rule_id,
                confidence=0.75,
                title=f"[semgrep] {rule_id}",
                explanation=message,
                evidence={
                    "source": "static-analysis",
                    "analyzer": "semgrep",
                    "rule_id": rule_id,
                },
                suggested_fix=extra.get("fix")
                if isinstance(extra.get("fix"), str)
                else None,
                state=None,
            )
        )
    return findings


def parse_bandit(results: list[dict[str, Any]]) -> list[Finding]:
    findings: list[Finding] = []
    for item in results:
        line_start, line_end = _clamp_lines(
            item.get("line_number"),
            item.get("end_col_offset") and item.get("line_number"),
        )
        test_id = str(item.get("test_id") or "bandit-issue")
        test_name = str(item.get("test_name") or test_id)
        findings.append(
            Finding(
                agent=AgentType.security,
                file=_normalize_path(str(item.get("filename") or "unknown")),
                line_start=line_start,
                line_end=line_end,
                severity=_map_severity(item.get("issue_severity"), Severity.medium),
                category=test_id,
                confidence=0.75,
                title=f"[bandit] {test_name}",
                explanation=str(item.get("issue_text") or test_name),
                evidence={
                    "source": "static-analysis",
                    "analyzer": "bandit",
                    "rule_id": test_id,
                    "confidence": item.get("issue_confidence"),
                },
                suggested_fix=None,
                state=None,
            )
        )
    return findings


def parse_ruff(results: list[dict[str, Any]]) -> list[Finding]:
    findings: list[Finding] = []
    for item in results:
        loc = item.get("location") or {}
        end_loc = item.get("end_location") or {}
        line_start, line_end = _clamp_lines(loc.get("row"), end_loc.get("row"))
        code = str(item.get("code") or "ruff")
        sev = Severity.medium if code.startswith("S") else Severity.low
        findings.append(
            Finding(
                agent=AgentType.security,
                file=_normalize_path(str(item.get("filename") or "unknown")),
                line_start=line_start,
                line_end=line_end,
                severity=sev,
                category=code,
                confidence=0.80,
                title=f"[ruff] {code}",
                explanation=str(item.get("message") or code),
                evidence={
                    "source": "static-analysis",
                    "analyzer": "ruff",
                    "rule_id": code,
                },
                suggested_fix=None,
                state=None,
            )
        )
    return findings


def parse_eslint(results: list[dict[str, Any]]) -> list[Finding]:
    findings: list[Finding] = []
    for file_entry in results:
        file_path = _normalize_path(str(file_entry.get("filePath") or "unknown"))
        for msg in file_entry.get("messages") or []:
            rule_id = str(msg.get("ruleId") or "eslint")
            line_start, line_end = _clamp_lines(msg.get("line"), msg.get("endLine"))
            sev_num = msg.get("severity")
            sev = Severity.high if sev_num == 2 else Severity.medium
            findings.append(
                Finding(
                    agent=AgentType.security,
                    file=file_path,
                    line_start=line_start,
                    line_end=line_end,
                    severity=sev,
                    category=rule_id,
                    confidence=0.75,
                    title=f"[eslint] {rule_id}",
                    explanation=str(msg.get("message") or rule_id),
                    evidence={
                        "source": "static-analysis",
                        "analyzer": "eslint",
                        "rule_id": rule_id,
                    },
                    suggested_fix=None,
                    state=None,
                )
            )
    return findings


def parse_gitleaks(results: list[dict[str, Any]]) -> list[Finding]:
    findings: list[Finding] = []
    for item in results:
        line_start, line_end = _clamp_lines(item.get("StartLine"), item.get("EndLine"))
        rule_id = str(item.get("RuleID") or "secret-leak")
        findings.append(
            Finding(
                agent=AgentType.security,
                file=_normalize_path(str(item.get("File") or "unknown")),
                line_start=line_start,
                line_end=line_end,
                severity=Severity.critical,
                category=f"secret-{rule_id}",
                confidence=0.90,
                title=f"[gitleaks] Potential secret ({rule_id})",
                explanation=str(
                    item.get("Description")
                    or f"Potential secret matched rule {rule_id}."
                ),
                evidence={
                    "source": "static-analysis",
                    "analyzer": "gitleaks",
                    "rule_id": rule_id,
                },
                suggested_fix="Remove hardcoded secret and rotate the credential.",
                state=None,
            )
        )
    return findings


PARSERS = {
    "semgrep": parse_semgrep,
    "bandit": parse_bandit,
    "ruff": parse_ruff,
    "eslint": parse_eslint,
    "gitleaks": parse_gitleaks,
}


def parse_analyzer_outputs(raw_outputs: dict[str, Any]) -> list[Finding]:
    """Parse combined JSON outputs from all analyzers into ``Finding`` objects."""
    findings: list[Finding] = []
    for analyzer_name, payload in raw_outputs.items():
        parser = PARSERS.get(analyzer_name)
        if parser is None or not isinstance(payload, dict):
            continue
        results = payload.get("results") or []
        if isinstance(results, list):
            findings.extend(parser(results))
    return findings
