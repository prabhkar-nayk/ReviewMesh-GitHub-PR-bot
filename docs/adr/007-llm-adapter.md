# ADR-007: Provider-Agnostic LLM Adapter with Strict Schema & Budgets (D7)

- **Status**: Accepted
- **Date**: 2026-11-29

## Context
LLM providers experience rate limits (429), transient 5xx outages, and occasional malformed JSON responses. Hardcoding a single SDK couples the entire pipeline to one vendor.

## Decision
All agent LLM calls go through a unified adapter interface enforcing:
1. Strict Pydantic JSON schema validation on every response.
2. Single automatic retry on malformed JSON, followed by graceful drop + PR summary notice (`test_acc_11`).
3. Exponential backoff on upstream 429/5xx errors, degrading gracefully without crashing the run.
4. Per-run token/tool budgets (`32,000` tokens, `50` tool calls) and daily USD caps (`$5.00/day` default).

## Consequences
- **Positive**: Cleanly handles blocked LLM endpoints and malformed outputs (`test_acc_11`) and prevents runaway cost loops (`test_acc_09`).
- **Negative**: Strict JSON rejection can drop valid prose findings if a model fails formatting twice.
- **Small-Team Merge Note**: Keep this as a lightweight shared module in `packages/shared` rather than introducing a separate LLM proxy service (e.g., LiteLLM) until multi-provider routing is needed.
