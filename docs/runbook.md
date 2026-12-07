# ReviewMesh Operations Runbook

> **Namespace**: `reviewmesh`  
> **Gateway Service**: `svc/gateway` (port `8000`)  
> **Admin Auth**: Bearer token from `secret/reviewmesh-secrets` (`ADMIN_API_TOKEN`)

---

## 1. Pause / Resume the Bot

### Global Kill-Switch (Redis key `reviewmesh:global_pause`)
```bash
# Port-forward Gateway (or use your Ingress URL)
kubectl -n reviewmesh port-forward svc/gateway 8089:8000 &
ADMIN_TOKEN=$(kubectl -n reviewmesh get secret reviewmesh-secrets -o jsonpath='{.data.ADMIN_API_TOKEN}' | base64 -d)

# Pause globally
curl -s -X POST http://localhost:8089/admin/pause \
  -H "Authorization: Bearer $ADMIN_TOKEN"
# -> {"global_paused":true}

# Resume globally
curl -s -X POST http://localhost:8089/admin/resume \
  -H "Authorization: Bearer $ADMIN_TOKEN"
# -> {"global_paused":false}
```

### Per-Repository Pause / Resume
```bash
REPO_ID=123456
curl -s -X POST "http://localhost:8089/admin/repositories/${REPO_ID}/pause" \
  -H "Authorization: Bearer $ADMIN_TOKEN"

curl -s -X POST "http://localhost:8089/admin/repositories/${REPO_ID}/resume" \
  -H "Authorization: Bearer $ADMIN_TOKEN"
```

*Verified on `kind-reviewmesh`: `POST /admin/pause` → `{"global_paused":true}`, `POST /admin/resume` → `{"global_paused":false}`.*

---

## 2. Rotate GitHub & LLM Keys

1. Update the Kubernetes Secret `reviewmesh-secrets` without downtime by patching the target keys (`GITHUB_WEBHOOK_SECRET`, `ADMIN_API_TOKEN`, or LLM/App credentials):
```bash
kubectl -n reviewmesh create secret generic reviewmesh-secrets \
  --from-literal=ADMIN_API_TOKEN="<new-admin-token>" \
  --from-literal=GITHUB_WEBHOOK_SECRET="<new-webhook-secret>" \
  --from-literal=DATABASE_URL="<existing-or-new-db-url>" \
  --from-literal=REDIS_URL="<existing-or-new-redis-url>" \
  --dry-run=client -o yaml | kubectl apply -f -
```
2. Trigger a rolling restart on services that read those secrets:
```bash
kubectl -n reviewmesh rollout restart deployment/gateway deployment/orchestrator deployment/agent-logic deployment/agent-security deployment/agent-tests
kubectl -n reviewmesh rollout status deployment/gateway --timeout=90s
```
3. Update the webhook secret in the GitHub App settings to match `GITHUB_WEBHOOK_SECRET`.

---

## 3. Roll Back a Release

```bash
# Inspect Helm release history
helm history reviewmesh -n reviewmesh

# Roll back to the previous healthy revision (e.g., revision 1)
helm rollback reviewmesh 1 -n reviewmesh --wait --timeout 5m

# Verify readiness
kubectl -n reviewmesh get pods
curl -s http://localhost:8089/readyz
# -> {"status":"ready"}
```

*Verified on `kind-reviewmesh`: `helm history reviewmesh -n reviewmesh` shows revision `1` (`reviewmesh-0.1.0`, `deployed`).*

---

## 4. Replay a Failed Run

1. List recent or failed runs:
```bash
curl -s "http://localhost:8089/admin/runs?limit=20" \
  -H "Authorization: Bearer $ADMIN_TOKEN"
```
2. Replay a specific `run_id` (enqueues a fresh event onto the Redis Stream):
```bash
RUN_ID="<uuid-from-runs-list>"
curl -s -X POST "http://localhost:8089/admin/runs/${RUN_ID}/replay" \
  -H "Authorization: Bearer $ADMIN_TOKEN"
```

> **Note**: Ensure Postgres migrations (`alembic upgrade head`) are applied before querying `/admin/runs` (see [postmortem-001.md](postmortem-001.md)).

---

## 5. Inspect & Drain the Dead Letter Queue (DLQ)

Messages that fail `max_retries` in the Orchestrator are moved to `reviewmesh:dlq`.

```bash
# Check DLQ depth
kubectl -n reviewmesh exec deploy/redis -- redis-cli XLEN reviewmesh:dlq

# Inspect up to 10 DLQ entries
kubectl -n reviewmesh exec deploy/redis -- redis-cli XRANGE reviewmesh:dlq - + COUNT 10

# After root cause is fixed, either replay runs via POST /admin/runs/{run_id}/replay
# or trim/drain processed DLQ entries:
kubectl -n reviewmesh exec deploy/redis -- redis-cli DEL reviewmesh:dlq
```

*Verified on `kind-reviewmesh`: `kubectl -n reviewmesh exec deploy/redis -- redis-cli XLEN reviewmesh:dlq` returned `0`.*

---

## 6. Handle a Cost Spike

1. **Immediate Mitigation**: Enable the global pause kill-switch (`POST /admin/pause`) or pause the offending repository (`POST /admin/repositories/{id}/pause`) to stop new runs immediately.
2. **Verify Automatic Circuit Breaker**: Confirm `DEFAULT_DAILY_BUDGET_USD` (`$5.00` default) and `DEFAULT_TOKEN_BUDGET` (`32,000`) halted the runaway repo (`reviewmesh_cost_usd_total` in Prometheus/Grafana).
3. **Inspect High-Cost Runs**: Query `GET /admin/runs` or Postgres `review_runs` / `daily_usage` ordered by `total_cost_usd DESC` to identify large diffs or retry loops.
4. **Recover**: Lower `max_inline_comments` or tighten `.reviewmesh.yml` path filters on the noisy repo, then `POST /admin/resume`.
