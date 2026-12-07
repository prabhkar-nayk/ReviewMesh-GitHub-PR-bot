# ADR-004: Three Specialized Agents vs. Single Monolithic Reviewer (D4)

- **Status**: Accepted
- **Date**: 2026-11-29

## Context
A single general-purpose prompt often misses subtle logic, resource-leak, or missing-test defects when security or formatting issues dominate the diff.

## Decision
ReviewMesh fans out to three specialized HTTP agent services in parallel: `agent-logic` (control flow, off-by-one, null checks, resource leaks), `agent-security` (injection, secrets, unsafe deserialization/YAML, prompt-injection defense), and `agent-tests` (untested branches and edge cases). Docs-only PRs skip code agents (`test_acc_06`).

## Consequences
- **Positive**: On the 32 seeded-defect PRs, multi-agent ReviewMesh achieved **100.0% recall** across all 8 defect categories vs **37.5% recall** for the single-agent baseline (which missed `missing-null-check`, `missing-test`, `off-by-one`, `resource-leak`, and `unsafe-yaml`).
- **Negative**: Higher median latency (`0.297 ms` vs `0.023 ms` in offline harness) and 3 extra Kubernetes Deployments to build, monitor, and deploy.
- **Small-Team Merge Note**: **Strongest candidate to merge.** For a small team, collapse `agent-logic`, `agent-security`, and `agent-tests` into three prompt/schema modules invoked concurrently via `asyncio.gather` inside the `orchestrator` service. Keep separate pods only when independent scaling or per-agent network isolation is needed.
