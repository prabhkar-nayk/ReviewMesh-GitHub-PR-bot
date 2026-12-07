# ADR-003: Redis Streams for Durable Async Decoupling (D3)

- **Status**: Accepted
- **Date**: 2026-11-29

## Context
GitHub webhooks require a fast `<10s` HTTP response, whereas multi-agent PR reviews take seconds to minutes and must survive pod restarts without dropping events or duplicating comments.

## Decision
The Gateway validates HMAC-SHA256 signatures, records delivery idempotency in Postgres, publishes a lightweight event to a Redis Stream (`XADD`) with W3C `traceparent` propagation, and immediately returns `202 accepted`. Orchestrator pods consume via a Redis Consumer Group (`XREADGROUP` / `XACK`), with a Dead Letter Queue (DLQ) for poison messages and KEDA `ScaledObject` scaling on stream lag.

## Consequences
- **Positive**: Surviving pod kills mid-fan-out (`test_acc_10`) and Redis/Postgres restarts (`Drill 6`) with zero lost events; KEDA scales orchestrators automatically on burst traffic.
- **Negative**: Adds Redis operational dependency and requires explicit `XPENDING` reclaim / DLQ drain procedures (documented in [runbook.md](../runbook.md)).
- **Small-Team Merge Note**: For low-volume teams (<50 PRs/day), Redis Streams can be replaced by a Postgres `SKIP LOCKED` job table to eliminate Redis entirely.
