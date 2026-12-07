"""
Prometheus metrics for the ReviewMesh Gateway service.
"""

from __future__ import annotations

from prometheus_client import Counter, Histogram

WEBHOOK_REQUESTS_TOTAL = Counter(
    "reviewmesh_gateway_webhook_requests_total",
    "Total inbound GitHub webhook requests by outcome and event type.",
    labelnames=("event_type", "outcome"),
)

WEBHOOK_DURATION_SECONDS = Histogram(
    "reviewmesh_gateway_webhook_duration_seconds",
    "End-to-end latency of POST /webhooks/github in seconds.",
    labelnames=("outcome",),
)

ADMIN_ACTIONS_TOTAL = Counter(
    "reviewmesh_gateway_admin_actions_total",
    "Total authenticated admin API calls by action.",
    labelnames=("action",),
)
