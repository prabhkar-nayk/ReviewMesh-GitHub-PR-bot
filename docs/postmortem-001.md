# Postmortem-001: `500 Internal Server Error` on `/admin/runs` After Postgres Restart

- **Date**: 2026-11-29
- **Severity**: Medium (Admin API `/admin/runs` unavailable; `/readyz` and Redis-backed `/admin/pause` unaffected)
- **Cluster**: `kind-reviewmesh` (namespace `reviewmesh`)

## Summary
During verification of the Operations Runbook on `kind-reviewmesh` immediately following Failure Drill 6 (`kubectl -n reviewmesh rollout restart deployment/postgres deployment/redis`), calling `GET /admin/runs?limit=3` returned `500 Internal Server Error`, while `GET /readyz` returned `200 OK` (`{"status":"ready"}`) and `POST /admin/pause` succeeded (`{"global_paused":true}`).

## Root Cause
Gateway logs revealed:
```text
sqlalchemy.exc.ProgrammingError: (psycopg.errors.UndefinedTable) relation "review_runs" does not exist
```
In the local `values-kind.yaml` deployment, the `postgres` Deployment used ephemeral container storage without a persistent volume claim (PVC) or an automated Helm `pre-install`/`post-install` Alembic migration Job (`alembic upgrade head`). When `deployment/postgres` was restarted in Drill 6, the new Postgres pod started with an empty database schema, while Gateway's `/readyz` only checked database connectivity (`SELECT 1`) rather than schema readiness.

## Impact
- `GET /admin/runs` and `POST /admin/runs/{id}/replay` failed with HTTP `500`.
- `POST /admin/pause` and `POST /admin/resume` continued working because they use Redis (`reviewmesh:global_pause`).
- No data was lost in production (incident occurred during local `kind-reviewmesh` drill).

## Resolution & Action Items
1. **Run Alembic migrations on startup / Helm hook**: Add a Kubernetes `Job` (`helm.sh/hook: post-install,post-upgrade` or `initContainer` on `orchestrator`/`gateway`) executing `alembic upgrade head` against `DATABASE_URL` so schema state is always converged.
2. **Use a PVC for Postgres**: Mount a `PersistentVolumeClaim` for Postgres data in non-ephemeral environments so pod restarts never wipe tables.
3. **Document in Runbook**: Added explicit migration prerequisite note to [runbook.md](runbook.md) Section 4.
