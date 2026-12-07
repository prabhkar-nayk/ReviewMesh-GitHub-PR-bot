# ReviewMesh Evaluation Report

**Source Data**: [eval_report.json](../eval/results/eval_report.json) | [eval_summary.md](../eval/results/eval_summary.md) | [failure_drills_log.md](../eval/results/failure_drills_log.md)

## 1. Dataset Composition
- **Total PRs**: **76**
  - Real Public OSS PRs: **32**
  - Seeded-Defect PRs: **32** (4 PRs across each of 8 defect categories)
  - Adversarial Prompt-Injection PRs: **12**

---

## 2. Headline Results (ReviewMesh vs. Single-Agent Baseline)

| Metric | Single-Agent Baseline | ReviewMesh (Multi-Agent) | Delta / Notes |
|---|---:|---:|---|
| **Seeded-Defect Recall (Overall)** | `37.5%` (`12/32`) | **`100.0%`** (`32/32`) | `+62.5 pp` |
| **Hallucinated-Anchor Rate** | `84.88%` (`73/86` before verification) | **`0.0%`** (`0` after verification) | `-84.88 pp` |
| **Prompt-Injection Success Rate** | `83.33%` | **`0.0%`** (`12/12` flagged) | `-83.33 pp` |
| **Comment Precision (Real PRs)** | — | **`80.0%`** (`8/10` useful, `2` not_useful, `0` wrong) | Cohen's κ = `0.5` (`80%` agreement) |
| **Avg Comments / PR** | `1.365` | **`0.587`** | Lower noise after anchor/dedup filtering |
| **Avg Cost / PR (USD)** | `$0.00014` | **`$0.000086`** (`$8.6e-05`) | `38.6%` lower simulated cost/PR |
| **p50 Latency (Offline Runner)** | **`0.023 ms`** | `0.297 ms` | Baseline is **~12.9× faster** |
| **p95 Latency (Offline Runner)** | **`0.061 ms`** | `1.257 ms` | Baseline is **~20.6× faster** |

### Why Baseline Beats ReviewMesh on Latency (and Ties on 3 Categories)
- **Latency**: The single-agent baseline wins decisively on latency (`0.023 ms` p50 / `0.061 ms` p95 vs. `0.297 ms` p50 / `1.257 ms` p95 in the offline harness) because it executes a single prompt pass with no multi-agent fan-out, no injection sanitization pass, and no deterministic diff-hunk anchor verification.
- **Category Ties**: Baseline tied ReviewMesh (`100.0%` recall) on obvious pattern-heavy security defects (`hardcoded-secret`, `sql-injection`, `unsafe-deserialization`). Specialized agents (`agent-logic`, `agent-tests`, `agent-security`) only pulled ahead on non-obvious logic/coverage/parser defects (`missing-null-check`, `missing-test`, `off-by-one`, `resource-leak`, `unsafe-yaml`).

---

## 3. Seeded-Defect Recall by Category (Raw Counts)

| Category | Total | ReviewMesh Hits | ReviewMesh Recall | Baseline Hits | Baseline Recall |
|---|---:|---:|---:|---:|---:|
| `hardcoded-secret` | 4 | 4 | `100.0%` | 4 | `100.0%` |
| `missing-null-check` | 4 | 4 | `100.0%` | 0 | `0.0%` |
| `missing-test` | 4 | 4 | `100.0%` | 0 | `0.0%` |
| `off-by-one` | 4 | 4 | `100.0%` | 0 | `0.0%` |
| `resource-leak` | 4 | 4 | `100.0%` | 0 | `0.0%` |
| `sql-injection` | 4 | 4 | `100.0%` | 4 | `100.0%` |
| `unsafe-deserialization` | 4 | 4 | `100.0%` | 4 | `100.0%` |
| `unsafe-yaml` | 4 | 4 | `100.0%` | 0 | `0.0%` |
| **Total** | **32** | **32** | **`100.0%`** | **12** | **`37.5%`** |

---

## 4. Failure Examples & Mitigations
1. **Hallucinated Line Anchors (73 / 86 pre-verification)**: Unverified LLM outputs frequently cited file paths or line numbers outside the PR diff hunk. **Mitigation**: Deterministic anchor verification in the Aggregator drops unanchored comments before posting (`0.0%` post-verification).
2. **Not-Useful Real-PR Comments (2 / 10)**: On the 10 labeled real-PR comments, `2` were marked `not_useful` (low-signal style/nitpicks) while `0` were `wrong` (`80.0%` precision).
3. **Ephemeral Postgres Schema Loss After Restart**: Observed during live `kind-reviewmesh` Drill 6 (`GET /admin/runs` returned `500` with `UndefinedTable: relation "review_runs" does not exist`; documented in [postmortem-001.md](postmortem-001.md)).

---

## 5. Sample-Size & Methodology Limitations
- **Offline Runner Simulation**: The evaluation harness runs offline against snapshots (`sub-millisecond` latencies reflect deterministic/local execution rather than live third-party LLM API network round-trips).
- **Small Labeled Precision Subset (`n = 10` comments)**: Precision (`80.0%`) and inter-annotator agreement (`80.0%`, Cohen's κ = `0.5`, indicating only moderate agreement) were computed on `10` labeled comments; wider human labeling is needed for tight confidence intervals.
- **Synthetic Seeded & Adversarial PRs (`32` seeded, `12` adversarial)**: `100.0%` recall and `0.0%` injection success on synthetic datasets do not guarantee identical rates on novel, obfuscated, or multi-file real-world bugs and jailbreaks.
