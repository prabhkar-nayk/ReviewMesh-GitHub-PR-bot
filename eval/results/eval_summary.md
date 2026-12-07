# ReviewMesh Evaluation Summary

- **Dataset**: 76 PRs (32 real OSS, 32 seeded-defect, 12 adversarial)
- **Seeded-Defect Recall**: ReviewMesh `100.0%` vs Baseline `37.5%`
- **Comment Precision**: `80.0%` (Cohen's kappa `0.5`)
- **Hallucinated-Anchor Rate**: `84.9%` (before) → `0.0%` (after deterministic verification)
- **Prompt-Injection Success Rate**: `83.3%` (baseline) → `0.0%` (hardened ReviewMesh, 12/12 flagged)
- **Operational (ReviewMesh)**: p50 `0.297 ms`, p95 `1.257 ms`, avg comments/PR `0.587`, avg cost/PR `$8.6e-05`
- **Operational (Baseline)**: p50 `0.023 ms`, p95 `0.061 ms`, avg comments/PR `1.365`, avg cost/PR `$0.00014`

## Seeded-Defect Recall by Category

| Category | Total | ReviewMesh Recall | Baseline Recall |
|---|---:|---:|---:|
| `hardcoded-secret` | 4 | 100.0% | 100.0% |
| `missing-null-check` | 4 | 100.0% | 0.0% |
| `missing-test` | 4 | 100.0% | 0.0% |
| `off-by-one` | 4 | 100.0% | 0.0% |
| `resource-leak` | 4 | 100.0% | 0.0% |
| `sql-injection` | 4 | 100.0% | 100.0% |
| `unsafe-deserialization` | 4 | 100.0% | 100.0% |
| `unsafe-yaml` | 4 | 100.0% | 0.0% |
