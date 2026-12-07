# ReviewMesh — 1-Page Interview Sheet, Resume Bullets & Demo Script

## 1. Architecture Elevator Pitch
ReviewMesh is an event-driven, multi-agent GitHub PR review system deployed on Kubernetes (`Gateway` → `Redis Streams` → `Orchestrator` → 3 specialized agents [`agent-logic`, `agent-security`, `agent-tests`] + 2 isolated MCP servers [`mcp-repo-reader`, `mcp-analysis`] → `PostgreSQL` + `OpenTelemetry`/`Prometheus`). It never executes untrusted PR code, verifies every inline comment anchor deterministically against the diff hunk, and enforces per-run token/tool budgets and daily USD caps.

## 2. Measured Results (From `eval_report.json` & `tests/acceptance`)
- **Dataset**: **76 PRs** (32 real OSS, 32 seeded-defect across 8 categories, 12 adversarial prompt-injection PRs).
- **Defect Recall**: **100.0% (32/32)** vs. **37.5% (12/32)** for a single-agent baseline (single-agent tied on `hardcoded-secret`, `sql-injection`, `unsafe-deserialization` but scored `0.0%` on `missing-null-check`, `missing-test`, `off-by-one`, `resource-leak`, `unsafe-yaml`).
- **Hallucinated-Anchor Elimination**: Reduced invalid line/file anchors from **84.88% (73/86)** pre-verification to **0.0% (0)** via deterministic diff-hunk verification.
- **Prompt-Injection Defense**: Reduced injection success rate from **83.33%** (unhardened baseline) to **0.0%** (**12/12** adversarial PRs flagged).
- **Comment Quality & Noise**: **80.0%** precision (`8/10` useful, `0` wrong; Cohen's κ = `0.5`), reducing average comments/PR from `1.365` (baseline) to `0.587`.
- **Reliability & Acceptance**: **12/12** automated acceptance tests passing (`tests/acceptance/test_acceptance_suite.py`) + live `kind` cluster drills (orchestrator pod kill recovery, webhook `200 duplicate` idempotency, Postgres/Redis rolling restart recovery to `{"status":"ready"}`).

## 3. Resume Bullets (Strictly Grounded in Measured Numbers)
- Architected **ReviewMesh**, an event-driven Kubernetes multi-agent PR review platform (FastAPI, Redis Streams, PostgreSQL, OpenTelemetry, Helm/KEDA) with isolated MCP tool servers and zero arbitrary PR code execution.
- Improved seeded-defect recall from **37.5% to 100.0%** across 8 bug categories (76-PR evaluation suite) while cutting average comments/PR from **1.365 to 0.587** (`80.0%` precision, `0` wrong comments).
- Eliminated **84.88% (73/86)** hallucinated inline comment anchors down to **0.0%** via deterministic unified-diff hunk verification, and reduced adversarial prompt-injection success from **83.33% to 0.0%** (`12/12` flagged).
- Verified fault tolerance with **12/12** automated acceptance tests and live Kubernetes failure drills (mid-fan-out orchestrator pod deletion, webhook redelivery idempotency, and Postgres/Redis restarts with zero lost events).

## 4. 2–3 Minute Demo Video Recording Script
> *Note: Record this locally as a 2–3 minute screen capture while `kind-reviewmesh` is running.*

1. **[0:00–0:35] Open PR & Trigger Webhook**: Open a test PR with a seeded defect (e.g., SQL injection or missing null check), or replay a signed webhook to `svc/gateway` (`202 accepted`), and show the inline review comment + summary appearing on the PR.
2. **[0:35–1:25] Inspect Observability (OTel Trace & Grafana)**: Show the W3C `trace_id` spanning `gateway` → `orchestrator` → `agent-*` → `mcp-*`, and point out `reviewmesh_queue_depth`, `reviewmesh_run_duration_seconds`, `reviewmesh_cost_usd_total`, and `reviewmesh_anchor_drops_total` on the Grafana dashboard.
3. **[1:25–2:15] Live Failure Drill (Kill Worker Pod & Watch Recovery)**: Run `kubectl -n reviewmesh delete pod -l app.kubernetes.io/name=orchestrator --wait=false`, watch Kubernetes reschedule a new `orchestrator` pod to `1/1 Running`, and show the in-flight run completing without duplicate comments (`200 duplicate` on redelivery).
4. **[2:15–2:45] Wrap-Up**: Briefly flash `docs/eval-report.md` (`100%` vs `37.5%` recall, `0.0%` hallucinated anchors, `0.0%` injection success).
