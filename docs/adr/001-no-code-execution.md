# ADR-001: No Arbitrary PR Code Execution (D1)

- **Status**: Accepted
- **Date**: 2026-11-29

## Context
Running untrusted pull request code (`pytest`, `npm test`, `setup.py`) exposes the review cluster to remote code execution (RCE), secret exfiltration, and lateral movement.

## Decision
ReviewMesh **never executes arbitrary PR code**. All static analysis runs inside `mcp-analysis` using deterministic, non-executing tools (`ruff`, `bandit`, `semgrep`/AST checks) in a non-root container (`runAsNonRoot: true`, `allowPrivilegeEscalation: false`, `readOnlyRootFilesystem: true`) with an `activeDeadlineSeconds: 60` cap and Kubernetes `NetworkPolicy` blocking egress.

## Consequences
- **Positive**: Eliminates RCE from malicious `conftest.py`, `package.json` postinstall scripts, or build hooks.
- **Negative**: Cannot catch runtime-only bugs or dynamic test failures; mitigated by `agent-tests` inspecting test coverage diffs statically.
- **Small-Team Merge Note**: For a 1–3 person team, `mcp-analysis` and `mcp-repo-reader` can be merged into a single read-only sidecar or in-process library if Kubernetes `NetworkPolicy` + container sandboxing are preserved for the analyzer subprocess.
