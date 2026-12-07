"""Unit tests for OpenTelemetry traceparent propagation and Prometheus metrics."""

from __future__ import annotations

import shared.metrics as shared_metrics  # noqa: F401
from fastapi.testclient import TestClient
from gateway.app import app
from opentelemetry.sdk.trace import TracerProvider
from shared.telemetry import extract_trace_context, inject_traceparent


def test_w3c_traceparent_round_trip_across_redis_fields() -> None:
    provider = TracerProvider()
    tracer = provider.get_tracer("test")

    with tracer.start_as_current_span("gateway.webhook") as parent_span:
        parent_trace_id = parent_span.get_span_context().trace_id
        fields = inject_traceparent({"delivery_id": "d-1"})

    assert "traceparent" in fields
    extracted_ctx = extract_trace_context(
        {k.encode("utf-8"): v.encode("utf-8") for k, v in fields.items()}
    )
    with tracer.start_as_current_span(
        "orchestrator.process_job", context=extracted_ctx
    ) as child_span:
        assert child_span.get_span_context().trace_id == parent_trace_id


def test_metrics_endpoint_exposes_all_required_reviewmesh_metrics() -> None:
    with TestClient(app) as client:
        resp = client.get("/metrics")
        assert resp.status_code == 200
        body = resp.text
        for metric_name in (
            "reviewmesh_queue_depth",
            "reviewmesh_run_duration_seconds",
            "reviewmesh_agent_latency_seconds",
            "reviewmesh_tokens_total",
            "reviewmesh_cost_usd_total",
            "reviewmesh_anchor_drops_total",
            "reviewmesh_injection_flags_total",
            "reviewmesh_feedback_ratio",
        ):
            assert metric_name in body, f"Missing {metric_name} in /metrics"
