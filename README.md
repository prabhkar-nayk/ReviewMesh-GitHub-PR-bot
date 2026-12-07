# ReviewMesh

**Event-driven, multi-agent GitHub Pull Request review platform** built with FastAPI, LangGraph, PostgreSQL, Redis Streams, isolated MCP tool servers, OpenTelemetry, and Kubernetes (Helm + KEDA).

ReviewMesh never executes untrusted PR code, defends against indirect prompt injection, and deterministically verifies every inline comment anchor against the PR unified diff before posting to GitHub.

---

## Measured Evaluation Results (76-PR Suite)

Evaluated offline across **76 PRs** (32 real permissive OSS PRs, 32 seeded-defect PRs across 8 bug categories, 12 adversarial prompt-injection PRs) in [docs/eval-report.md](docs/eval-report.md):

| Metric | Single-Agent Baseline | ReviewMesh |
|---|---:|---:|
| **Seeded-Defect Recall (32 PRs, 8 categories)** | `37.5%` | **`100.0%`** |
| **Hallucinated Inline Anchor Rate** | `84.88%` (before verification) | **`0.0%`** (after `unidiff` verification) |
| **Prompt-Injection Success Rate (12 Adversarial PRs)** | `83.33%` | **`0.0%`** (`12/12` flagged) |
| **Comment Precision (Real PRs)** | — | **`80.0%`** (`0` wrong comments, κ = `0.5`) |
| **Average Comments / PR** | `1.365` | **`0.587`** |
| **Acceptance & Failure Drills** | — | **`12/12`** passing (`0` lost events) |

*(Baseline runs faster on raw offline latency [`0.023 ms` vs `0.297 ms` p50] due to single-pass execution without multi-agent fan-out or diff verification; see [docs/eval-report.md](docs/eval-report.md) for category breakdowns and sample-size caveats.)*

---

## Architecture

```text
GitHub Webhook (HMAC-SHA256)
   │
   ▼
Gateway (FastAPI) ──► PostgreSQL (idempotency, installs/repos, review_runs, findings)
   │
   ▼ Redis Streams (reviewmesh:jobs + W3C traceparent + reviewmesh:dlq)
Orchestrator (LangGraph + AsyncPostgresSaver + XAUTOCLAIM)
   ├── fetch_context ──► GitHub App REST API (PR changed files & unified diffs)
   ├── plan          ──► mcp-repo-reader (.reviewmesh.yml, rules-first routing)
   ├── fan_out       ──► agent-logic     (off-by-one, leaks, null checks)
   │                 ──► agent-security  ──► mcp-analysis (Docker/K8s offline sandbox)
   │                 ──► agent-tests     ──► mcp-repo-reader (missing branch coverage)
   ├── aggregate     ──► deterministic unidiff anchor check, dedup & budgets
   └── post          ──► GitHub Pull Request Review API (inline + summary comments)
```

- **Gateway (`services/gateway`)**: Verifies HMAC-SHA256 signatures, auto-registers installations/repositories, enforces delivery idempotency (`webhook_deliveries`), handles PR slash commands (`/review`, `/explain`, `/dismiss`), exposes `/admin/*` kill-switches, and publishes jobs with W3C `traceparent`.
- **Orchestrator (`services/orchestrator`)**: Checkpointed LangGraph state machine (`fetch_context → plan → fan_out_reviewers → aggregate → post`), `XAUTOCLAIM` crash recovery, `reviewmesh:dlq` dead-lettering, per-run/daily USD caps, and advisory-locked Alembic startup migrations (`packages/shared/db/migrate.py`).
- **Reviewer Agents (`services/agent-logic`, `agent-security`, `agent-tests`)**: Parallel FastAPI services supporting any OpenAI-compatible chat completions API (OpenAI, Cohere Compatibility API, etc.) with strict schema normalization (`packages/shared/agent_runtime.py`) plus deterministic diff-line fallback rules.
- **MCP Servers (`services/mcp-repo-reader`, `services/mcp-analysis`)**: Read-only GitHub file reader and offline static analysis sandbox (`images/analyzer`: Semgrep, Bandit, Ruff, ESLint, Gitleaks with `--network=none`, read-only FS, UID `10001`).

---

## Quickstart (Docker Compose)

1. **Install dependencies & configure environment**:
   ```bash
   uv sync --all-packages
   cp .env.example .env
   ```
   Fill in `GITHUB_APP_ID`, `GITHUB_WEBHOOK_SECRET`, and place your GitHub App `.pem` file in `keys/` (matching `GITHUB_PRIVATE_KEY_PATH` in `deploy/docker-compose.yml`). Optionally set `LLM_API_KEY`, `OPENAI_BASE_URL`, and `LLM_MODEL` (for example Cohere's OpenAI compatibility endpoint `https://api.cohere.ai/compatibility/v1` with `command-r7b-12-2024`).

2. **Build & start all services** (Alembic migrations run automatically via `migrate` and startup locks):
   ```bash
   docker build -t reviewmesh-analyzer:dev -f images/analyzer/Dockerfile images/analyzer
   docker compose --env-file .env -f deploy/docker-compose.yml up -d --build
   ```

3. **Forward GitHub webhooks locally (optional, using Smee or ngrok)**:
   ```bash
   npx smee-client --url https://smee.io/<YOUR_CHANNEL> --target http://localhost:8000/webhooks/github
   ```

4. **Check health & Swagger UI**:
   - Readiness: `http://localhost:8000/readyz`
   - API / Admin Docs: `http://localhost:8000/docs`

---

## Testing & Evaluation

```bash
# Unit, contract, and Testcontainers integration tests
uv run pytest packages/shared/tests services/gateway/tests services/orchestrator/tests services/mcp-analysis/tests -v

# 12 automated acceptance scenarios
uv run pytest tests/acceptance -v

# Fast offline smoke evaluation & full 76-PR evaluation harness
uv run python eval/smoke_eval.py
uv run python -m eval.run_eval
```

---

## Kubernetes & Production Deployment

- **Local `kind` cluster**:
  ```bash
  kind create cluster --name reviewmesh
  helm upgrade --install keda kedacore/keda -n keda --create-namespace
  helm upgrade --install reviewmesh deploy/helm/reviewmesh \
    -n reviewmesh -f deploy/helm/reviewmesh/values-kind.yaml --wait --timeout 5m
  ```
- **Production (`k3s` / Managed K8s)**: Install Ingress-NGINX, `cert-manager`, KEDA, and `kube-prometheus-stack`, create `reviewmesh-secrets`, and deploy via `deploy/helm/reviewmesh` (CI/CD workflows are in `.github/workflows/ci.yml` and `.github/workflows/cd.yml`).
- **Burst load verification**:
  ```bash
  uv run python eval/burst_test.py
  ```

---

## Documentation

- **Architecture Decision Records**: [docs/adr/](docs/adr/) (`001-no-code-execution.md` – `007-llm-adapter.md`)
- **Threat Model & Adversarial Results**: [docs/threat-model.md](docs/threat-model.md)
- **Operations Runbook**: [docs/runbook.md](docs/runbook.md)
- **Postmortem-001**: [docs/postmortem-001.md](docs/postmortem-001.md)
- **Full Evaluation Report**: [docs/eval-report.md](docs/eval-report.md)
- **Failure Drills Log**: [eval/results/failure_drills_log.md](eval/results/failure_drills_log.md)
