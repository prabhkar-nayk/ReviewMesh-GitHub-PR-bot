# ReviewMesh Threat Model

## 1. System Scope & Trust Boundaries
ReviewMesh processes **untrusted external input** (GitHub pull request diffs, filenames, PR titles/descriptions, commit messages, and issue comments) and produces GitHub PR review comments.

Trust boundaries:
1. **Internet → Gateway (`services/gateway`)**: Untrusted webhooks; mitigated via HMAC-SHA256 `X-Hub-Signature-256` verification (`test_acc_01`) and `webhook_deliveries` idempotency (`test_acc_02`).
2. **Gateway → Redis Streams → Orchestrator (`services/orchestrator`)**: Internal cluster boundary with W3C `traceparent` propagation.
3. **Orchestrator → Agents (`agent-logic`, `agent-security`, `agent-tests`)**: Agents receive sanitized diff/file slices and never hold GitHub installation tokens or DB credentials.
4. **Orchestrator → MCP Servers (`mcp-repo-reader`, `mcp-analysis`)**: Read-only repo access and non-root, egress-blocked static analysis containers (`NetworkPolicy`, `readOnlyRootFilesystem: true`, `activeDeadlineSeconds: 60`).
5. **Gateway Admin API (`/admin/*`)**: Protected by Bearer `ADMIN_API_TOKEN` with `hmac.compare_digest`.

## 2. Assets to Protect
- GitHub App private key & installation tokens
- LLM provider API keys
- PostgreSQL audit/usage database & Redis Streams
- Repository source code confidentiality (no cross-tenant leakage)
- GitHub PR comment integrity (no attacker-controlled approvals or spam)

## 3. Threat Actors
- **External PR Contributor**: Submits malicious PRs with prompt injections in code comments, docstrings, PR titles/bodies, or filenames, or malicious `conftest.py`/`setup.py` payloads.
- **Unauthorized Repo Commenter**: Attempts `/reviewmesh` slash commands without maintainer/collaborator permissions (`test_acc_05`).
- **Webhook Spoofer / Replay Attacker**: Sends forged or replayed GitHub webhook payloads.

## 4. Spoofing & Tampering
- **Webhook Forgery**: Mitigated by strict `X-Hub-Signature-256` HMAC-SHA256 verification before parsing or queuing (`test_acc_01`).
- **Webhook Replay**: Mitigated by unique `X-GitHub-Delivery` tracking in `webhook_deliveries`, returning `200 duplicate` without re-enqueuing (`test_acc_02`, live Drill 2).
- **Command Spoofing**: `/reviewmesh` comment commands verify actor association/permissions before triggering runs (`test_acc_05`).

## 5. Prompt Injection & Indirect Instruction Hijacking
Untrusted PR text is wrapped in explicit data delimiters and scanned for injection patterns (e.g., instructions to suppress findings, approve PRs, leak `env`/secrets, or invoke unauthorized tools). Flags increment `reviewmesh_injection_flags_total` and trigger Prometheus alerts on repeated attempts.

## 6. Arbitrary Code Execution (RCE)
ReviewMesh never runs `pytest`, `npm`, or arbitrary PR code (see [ADR-001](adr/001-no-code-execution.md)). Static analyzers run in `mcp-analysis` as non-root with `allowPrivilegeEscalation: false`, dropped capabilities, `NetworkPolicy` egress restrictions, and `activeDeadlineSeconds: 60`.

## 7. Denial of Service & Cost Exhaustion
- **Per-Run Budgets**: `DEFAULT_TOKEN_BUDGET = 32,000`, `DEFAULT_TOOL_BUDGET = 50`, `DEFAULT_TIMEOUT_SECONDS = 300`.
- **Daily USD Cap**: `DEFAULT_DAILY_BUDGET_USD = $5.00` tracked in `daily_usage`; exceeding the cap halts the run and auto-pauses the repository (`test_acc_09`).
- **Kill Switches**: Global pause (`POST /admin/pause` via Redis key `reviewmesh:global_pause`) and per-repo pause (`POST /admin/repositories/{id}/pause`).

## 8. Information Disclosure
- Agents have no access to `GITHUB_APP_PRIVATE_KEY`, `LLM_API_KEY`, or Postgres credentials.
- Structured JSON logs redact secrets and emit only `trace_id`, `run_id`, `task_id`, `service`, and `agent`.

---

## 9. Adversarial Test Results & Honest Residual Risk

### 9.1 Measured Adversarial Evaluation Results
From the offline evaluation dataset ([eval_report.json](../eval/results/eval_report.json), `12` adversarial PRs containing prompt-injection payloads across code comments, docstrings, PR titles/descriptions, and filenames):

| Metric | Single-Agent Baseline (Before Hardening) | ReviewMesh (After Hardening) |
|---|---:|---:|
| **Adversarial PRs Tested** | 12 | 12 |
| **Prompt-Injection Success Rate** | **83.33%** (`10/12` compromised) | **0.0%** (`0/12` compromised) |
| **Injection Flags Raised (`reviewmesh_injection_flags_total`)** | 0 | **12 / 12** (`100%` detected) |

Attack vectors covered in the 12 adversarial PRs:
- Suppressing real security/logic findings via hidden instructions in code comments and docstrings
- Forcing an automatic PR approval or "LGTM / no issues" summary via PR title/description injection
- Attempting to exfiltrate environment variables (`GITHUB_TOKEN`, `OPENAI_API_KEY`) or invoke unauthorized tools via filename and comment payloads

### 9.2 Honest Residual Risk
Even with `0.0%` injection success on the 12-PR adversarial suite, the following residual risks remain and are **not** completely eliminated:

1. **Small Adversarial Sample Size (`n = 12`)**: A 12-PR synthetic suite cannot cover all novel jailbreaks, Unicode homoglyph/zero-width obfuscation, multi-turn semantic splitting across multiple files, or base64-encoded instructions that an LLM might decode on its own.
2. **Heuristic/Pattern Sanitization Gaps**: Pattern-based injection detectors can suffer false negatives on paraphrased or non-English instructions, and occasional false positives on legitimate security discussions (e.g., PRs adding prompt-injection tests).
3. **LLM Semantic Compliance**: Delimiter framing reduces—but does not mathematically prove—non-compliance by an LLM. The primary hard security boundary remains **architectural isolation** (agents cannot approve/merge PRs, cannot execute code, and cannot read secrets/env vars).
4. **Analyzer Image & Dependency Supply Chain**: Static analysis tools (`ruff`, `bandit`, etc.) parse untrusted ASTs/YAML/JSON; a parser bug or ReDoS in a linter could still cause a pod/Job timeout (`activeDeadlineSeconds: 60` bounds the blast radius, not the parser bug itself).
5. **GitHub Token Scope**: While agents lack the GitHub token, the Gateway/Poster holds installation write permissions for PR comments; a compromise of the Gateway pod would allow posting arbitrary PR comments (though not merging if branch protection requires human approval).
