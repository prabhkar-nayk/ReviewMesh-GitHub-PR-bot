"""Unit tests for the ReviewMesh Sandboxed Analysis MCP Server."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from mcp_analysis import app as mcp_app_module
from mcp_analysis.config import AnalysisSettings
from mcp_analysis.parsers import parse_analyzer_outputs
from mcp_analysis.sandbox import build_k8s_job_manifest, sanitize_rel_path
from shared.schemas import AgentType, Severity


def test_sanitize_rel_path_rejects_traversal() -> None:
    assert sanitize_rel_path("src/app.py") == "src/app.py"
    with pytest.raises(ValueError):
        sanitize_rel_path("../etc/passwd")
    with pytest.raises(ValueError):
        sanitize_rel_path("a/../../secret")


def test_parse_all_five_analyzers_into_findings() -> None:
    raw = {
        "semgrep": {
            "ok": True,
            "results": [
                {
                    "check_id": "python.lang.security.audit.sqli",
                    "path": "/workspace/app/db.py",
                    "start": {"line": 12},
                    "end": {"line": 14},
                    "extra": {"message": "SQL injection risk", "severity": "ERROR"},
                }
            ],
        },
        "bandit": {
            "ok": True,
            "results": [
                {
                    "test_id": "B301",
                    "test_name": "pickle",
                    "filename": "/workspace/app/cache.py",
                    "line_number": 8,
                    "issue_severity": "HIGH",
                    "issue_confidence": "HIGH",
                    "issue_text": "Unsafe pickle.loads",
                }
            ],
        },
        "ruff": {
            "ok": True,
            "results": [
                {
                    "code": "S105",
                    "filename": "/workspace/app/cfg.py",
                    "location": {"row": 3},
                    "end_location": {"row": 3},
                    "message": "Possible hardcoded password",
                }
            ],
        },
        "eslint": {
            "ok": True,
            "results": [
                {
                    "filePath": "/workspace/web/index.js",
                    "messages": [
                        {
                            "ruleId": "security/detect-eval-with-expression",
                            "severity": 2,
                            "line": 5,
                            "endLine": 5,
                            "message": "eval with variable",
                        }
                    ],
                }
            ],
        },
        "gitleaks": {
            "ok": True,
            "results": [
                {
                    "RuleID": "github-pat",
                    "File": "/workspace/env.txt",
                    "StartLine": 1,
                    "EndLine": 1,
                    "Description": "GitHub PAT",
                }
            ],
        },
    }

    findings = parse_analyzer_outputs(raw)
    assert len(findings) == 5
    assert all(f.agent == AgentType.security for f in findings)
    assert all(f.state is None for f in findings)
    assert all(f.evidence["source"] == "static-analysis" for f in findings)
    assert {f.evidence["analyzer"] for f in findings} == {
        "semgrep",
        "bandit",
        "ruff",
        "eslint",
        "gitleaks",
    }
    gitleaks_finding = next(f for f in findings if f.evidence["analyzer"] == "gitleaks")
    assert gitleaks_finding.severity == Severity.critical


def test_k8s_job_manifest_hardening() -> None:
    settings = AnalysisSettings(
        sandbox_backend="kubernetes",
        sandbox_timeout_seconds=60,
        json_logs=False,
    )
    manifest = build_k8s_job_manifest(
        job_name="job-1",
        configmap_name="cm-1",
        analyzers=["semgrep", "bandit"],
        settings=settings,
    )
    spec = manifest["spec"]
    assert spec["activeDeadlineSeconds"] == 60
    assert spec["ttlSecondsAfterFinished"] == 60
    assert manifest["metadata"]["labels"]["network-egress"] == "none"

    pod_spec = spec["template"]["spec"]
    assert pod_spec["securityContext"]["runAsNonRoot"] is True
    assert pod_spec["securityContext"]["runAsUser"] == 10001
    container_sec = pod_spec["containers"][0]["securityContext"]
    assert container_sec["readOnlyRootFilesystem"] is True
    assert container_sec["allowPrivilegeEscalation"] is False
    assert container_sec["capabilities"]["drop"] == ["ALL"]


def test_run_analysis_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_runner = AsyncMock()
    fake_runner.run = AsyncMock(
        return_value={
            "bandit": {
                "ok": True,
                "results": [
                    {
                        "test_id": "B105",
                        "test_name": "hardcoded_password_string",
                        "filename": "/workspace/auth.py",
                        "line_number": 2,
                        "issue_severity": "MEDIUM",
                        "issue_text": "Hardcoded password",
                    }
                ],
            }
        }
    )
    monkeypatch.setattr(mcp_app_module, "_get_runner", lambda _settings: fake_runner)

    with TestClient(mcp_app_module.app) as client:
        assert client.get("/healthz").status_code == 200
        resp = client.post(
            "/tools/run_analysis",
            json={
                "analyzers": ["bandit"],
                "files": {"auth.py": "PASSWORD = 'secret'\n"},
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["findings"]) == 1
        assert data["findings"][0]["file"] == "auth.py"
        assert data["findings"][0]["state"] is None
        assert data["tool_statuses"]["bandit"]["count"] == 1
