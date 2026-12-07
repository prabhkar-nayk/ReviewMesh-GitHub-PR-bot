#!/usr/bin/env python3
"""
Offline static-analysis entrypoint inside the reviewmesh-analyzer container.

Runs requested analyzers against ``--target`` (mounted read-only) and prints a
single JSON object to stdout mapping each analyzer name to its raw output.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from typing import Any

SUPPORTED_ANALYZERS = ("semgrep", "bandit", "ruff", "eslint", "gitleaks")


def _run_cmd(cmd: list[str]) -> tuple[int, str, str]:
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return proc.returncode, proc.stdout, proc.stderr


def run_semgrep(target: str) -> dict[str, Any]:
    rc, out, err = _run_cmd(
        [
            "semgrep",
            "scan",
            "--config",
            "/opt/semgrep-rules/security.yaml",
            "--json",
            "--no-git-ignore",
            "--metrics=off",
            target,
        ]
    )
    if not out.strip():
        return {"ok": rc == 0, "results": [], "stderr": err.strip()}
    try:
        parsed = json.loads(out)
        return {"ok": True, "results": parsed.get("results", []), "errors": parsed.get("errors", [])}
    except json.JSONDecodeError:
        return {"ok": False, "results": [], "stderr": err.strip() or out[:500]}


def run_bandit(target: str) -> dict[str, Any]:
    rc, out, err = _run_cmd(["bandit", "-r", target, "-f", "json", "-q"])
    if not out.strip():
        return {"ok": rc in (0, 1), "results": [], "stderr": err.strip()}
    try:
        parsed = json.loads(out)
        return {"ok": True, "results": parsed.get("results", [])}
    except json.JSONDecodeError:
        return {"ok": False, "results": [], "stderr": err.strip() or out[:500]}


def run_ruff(target: str) -> dict[str, Any]:
    rc, out, err = _run_cmd(
        ["ruff", "check", "--select", "S,B,E,F", "--output-format", "json", "--no-cache", target]
    )
    if not out.strip():
        return {"ok": rc in (0, 1), "results": [], "stderr": err.strip()}
    try:
        parsed = json.loads(out)
        return {"ok": True, "results": parsed if isinstance(parsed, list) else []}
    except json.JSONDecodeError:
        return {"ok": False, "results": [], "stderr": err.strip() or out[:500]}


def run_eslint(target: str) -> dict[str, Any]:
    rc, out, err = _run_cmd(
        [
            "eslint",
            "--config",
            "/opt/eslint/eslint.config.mjs",
            "--format",
            "json",
            "--no-error-on-unmatched-pattern",
            target,
        ]
    )
    if not out.strip():
        return {"ok": rc in (0, 1), "results": [], "stderr": err.strip()}
    try:
        parsed = json.loads(out)
        return {"ok": True, "results": parsed if isinstance(parsed, list) else []}
    except json.JSONDecodeError:
        return {"ok": False, "results": [], "stderr": err.strip() or out[:500]}


def run_gitleaks(target: str) -> dict[str, Any]:
    import pathlib

    report_file = pathlib.Path("/tmp/gitleaks-report.json")
    if report_file.exists():
        report_file.unlink()
    rc, _out, err = _run_cmd(
        [
            "gitleaks",
            "detect",
            "--no-git",
            "--source",
            target,
            "--report-format",
            "json",
            "--report-path",
            str(report_file),
            "--exit-code",
            "0",
        ]
    )
    if not report_file.exists():
        return {"ok": rc == 0, "results": [], "stderr": err.strip()}
    raw = report_file.read_text(encoding="utf-8").strip()
    if not raw:
        return {"ok": rc == 0, "results": [], "stderr": err.strip()}
    try:
        parsed = json.loads(raw)
        return {"ok": True, "results": parsed if isinstance(parsed, list) else []}
    except json.JSONDecodeError:
        return {"ok": False, "results": [], "stderr": err.strip() or raw[:500]}


RUNNERS = {
    "semgrep": run_semgrep,
    "bandit": run_bandit,
    "ruff": run_ruff,
    "eslint": run_eslint,
    "gitleaks": run_gitleaks,
}


def main() -> int:
    parser = argparse.ArgumentParser(description="Run offline ReviewMesh analyzers.")
    parser.add_argument(
        "--analyzers",
        default=",".join(SUPPORTED_ANALYZERS),
        help="Comma-separated list of analyzers to run.",
    )
    parser.add_argument("--target", default="/workspace", help="Target directory.")
    args = parser.parse_args()

    selected = [a.strip() for a in args.analyzers.split(",") if a.strip()]
    output: dict[str, Any] = {}
    for name in selected:
        runner = RUNNERS.get(name)
        if runner is None:
            output[name] = {"ok": False, "results": [], "stderr": f"Unknown analyzer: {name}"}
            continue
        output[name] = runner(args.target)

    sys.stdout.write(json.dumps(output, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
