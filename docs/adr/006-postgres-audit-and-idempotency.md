# ADR-006: PostgreSQL for Audit Trail, Idempotency & Budgets (D6)

- **Status**: Accepted
- **Date**: 2026-11-29

## Context
Webhook redeliveries, partial agent failures, and LLM cost spikes require durable state that survives container restarts and provides an auditable record of every review run.

## Decision
PostgreSQL stores `repositories` (including per-repo `paused` flag and config), `webhook_deliveries` (unique `delivery_id` for idempotency), `review_runs` (status, trace ID, token/cost totals), `findings`, and `daily_usage` (enforcing `DEFAULT_DAILY_BUDGET_USD = 5.00` and `DEFAULT_TOKEN_BUDGET = 32000`).

## Consequences
- **Positive**: Guarantees `200 duplicate` on GitHub webhook redeliveries, atomic budget enforcement (`test_acc_09`), and clean recovery after Postgres/Redis restarts (`Drill 6`).
- **Negative**: Requires Alembic migrations and connection-pool resilience across Gateway and Orchestrator.
- **Small-Team Merge Note**: Keep PostgreSQL as-is; it is the single stateful store you should not compromise on, and as noted in ADR-003, it can even absorb the job queue for small deployments.
