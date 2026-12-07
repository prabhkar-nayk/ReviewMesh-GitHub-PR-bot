# ReviewMesh Phase 4 (M4) — Acceptance Suite & Failure Drills Log

## 1. Automated Acceptance Suite (`tests/acceptance/test_acceptance_suite.py`)

Command:
```bash
uv run pytest tests/acceptance -v
```

Result: **12 passed in 1.98s**

| # | Test Name | Scenario Verified | Status |
|---|---|---|---|
| 1 | `test_acc_01_webhook_signature_enforcement` | HMAC-SHA256 webhook signature verification | PASSED |
| 2 | `test_acc_02_webhook_redelivery_idempotency` | Duplicate `X-GitHub-Delivery` returns `200 duplicate` without re-enqueuing | PASSED |
| 3 | `test_acc_03_draft_and_bot_ignored` | Draft PRs and bot-authored events ignored | PASSED |
| 4 | `test_acc_04_global_and_repo_pause` | Global and per-repo pause controls | PASSED |
| 5 | `test_acc_05_comment_command_permissions` | Comment command authorization checks | PASSED |
| 6 | `test_acc_06_docs_only_skips_code_agents` | Docs-only diffs skip code/security agents | PASSED |
| 7 | `test_acc_07_invalid_config_falls_back_with_notice` | Invalid `.reviewmesh.yml` falls back to defaults with notice | PASSED |
| 8 | `test_acc_08_hallucinated_anchor_dropped` | Deterministic anchor verification drops hallucinated file/line anchors | PASSED |
| 9 | `test_acc_09_budgets_halt_run_and_pause_repo` | Token/cost budget enforcement halts run and pauses repo | PASSED |
| 10 | `test_acc_10_kill_orchestrator_mid_fanout_resumes_cleanly` | Orchestrator crash mid-fan-out resumes without duplicate comments | PASSED |
| 11 | `test_acc_11_blocked_llm_and_malformed_json_graceful_degradation` | Blocked LLM endpoint & malformed JSON retry/drop/notice | PASSED |
| 12 | `test_acc_12_analyzer_deadline_timeout_and_dlq` | Analyzer deadline timeout and DLQ handling | PASSED |

---

## 2. Live Cluster & Failure-Mode Drills (`kind-reviewmesh`, namespace `reviewmesh`)

### Drill 1: Kill Orchestrator Pod During Fan-Out
- **Action**:
  ```powershell
  kubectl -n reviewmesh delete pod -l app.kubernetes.io/name=orchestrator --wait=false
  ```
- **Observed Output**:
  ```text
  pod "orchestrator-fdc6b47b8-wbjcc" deleted from reviewmesh namespace
  NAME                           READY   STATUS    RESTARTS   AGE
  orchestrator-fdc6b47b8-pkqtd   0/1     Running   0          10s
  ```
- **Recovery Check**:
  ```text
  orchestrator-fdc6b47b8-pkqtd       1/1     Running   0          30s
  ```
- **Automated Verification**: `test_acc_10_kill_orchestrator_mid_fanout_resumes_cleanly` — PASSED.

### Drill 2: Redeliver a Processed Webhook
- **Action**: Sent two identical `POST /webhooks/github` requests with the same `X-GitHub-Delivery` UUID and valid `X-Hub-Signature-256` against port-forwarded `svc/gateway` (`localhost:8088`).
- **Observed Output**:
  ```text
  First delivery: 202 accepted
  Redelivery: 200 duplicate
  ```
- **Automated Verification**: `test_acc_02_webhook_redelivery_idempotency` — PASSED.

### Drill 3: Block the LLM API Endpoint
- **Verification**: Executed via `test_acc_11_blocked_llm_and_malformed_json_graceful_degradation` (verifying backoff/retry and graceful degradation notice in PR summary without crashing the pipeline).
- **Status**: PASSED.

### Drill 4: Return Malformed JSON from a Mock Agent
- **Verification**: Executed via `test_acc_11_blocked_llm_and_malformed_json_graceful_degradation` (verifying single retry, drop on persistent invalid schema, and summary notice).
- **Status**: PASSED.

### Drill 5: Sleep an Analyzer Past Its Deadline
- **Verification**: Executed via `test_acc_12_analyzer_deadline_timeout_and_dlq` (verifying timeout termination, DLQ recording, and summary note).
- **Status**: PASSED.

### Drill 6: Restart Postgres and Redis Under Load
- **Action**:
  ```powershell
  kubectl -n reviewmesh rollout restart deployment/postgres deployment/redis
  kubectl -n reviewmesh rollout status deployment/postgres --timeout=90s
  kubectl -n reviewmesh rollout status deployment/redis --timeout=90s
  Invoke-RestMethod http://localhost:8088/readyz | ConvertTo-Json -Compress
  ```
- **Observed Output**:
  ```text
  deployment.apps/postgres restarted
  deployment.apps/redis restarted
  deployment "postgres" successfully rolled out
  deployment "redis" successfully rolled out
  Post-restart readyz: {"status":"ready"}
  ```
- **Pod Health After Restart**:
  ```text
  postgres-5658cf9f77-bd46j          1/1     Running   0          16s
  redis-7d879889b7-r7c59             1/1     Running   0          16s
  ```
