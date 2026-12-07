"""
Shared Prometheus metrics for all ReviewMesh services.

Every service exposes ``GET /metrics`` (or an HTTP metrics port for worker
processes) using these canonical metric names.
"""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

QUEUE_DEPTH = Gauge(
    "reviewmesh_queue_depth",
    "Current number of entries in the ReviewMesh job stream.",
    labelnames=("stream",),
)

RUN_DURATION_SECONDS = Histogram(
    "reviewmesh_run_duration_seconds",
    "End-to-end duration of a ReviewMesh orchestrator run in seconds.",
    labelnames=("status",),
)

AGENT_LATENCY_SECONDS = Histogram(
    "reviewmesh_agent_latency_seconds",
    "Per-agent execution latency in seconds.",
    labelnames=("agent", "status"),
)

TOKENS_TOTAL = Counter(
    "reviewmesh_tokens_total",
    "Total LLM tokens consumed by ReviewMesh agents.",
    labelnames=("agent",),
)

COST_USD_TOTAL = Counter(
    "reviewmesh_cost_usd_total",
    "Total estimated USD cost across ReviewMesh agents.",
    labelnames=("agent",),
)

ANCHOR_DROPS_TOTAL = Counter(
    "reviewmesh_anchor_drops_total",
    "Total findings demoted/dropped due to hallucinated or invalid diff anchors.",
)

INJECTION_FLAGS_TOTAL = Counter(
    "reviewmesh_injection_flags_total",
    "Total prompt/diff injection or suspicious input flags raised.",
    labelnames=("source",),
)

FEEDBACK_RATIO = Gauge(
    "reviewmesh_feedback_ratio",
    "Ratio of positive (+1) feedback to total reactions captured.",
    labelnames=("feedback_type",),
)
