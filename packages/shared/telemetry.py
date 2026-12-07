"""
Shared OpenTelemetry instrumentation and W3C traceparent propagation.

Provides:
  - ``configure_otel(service_name)``: configures TracerProvider + OTLP HTTP
    exporter (when ``OTEL_EXPORTER_OTLP_ENDPOINT`` is set) and instruments
    httpx, SQLAlchemy, and Redis.
  - ``instrument_fastapi(app)``: instruments a FastAPI application.
  - ``inject_traceparent(carrier)`` / ``extract_trace_context(carrier)``:
    propagates W3C ``traceparent`` across Redis Streams so one ``trace_id``
    spans Gateway -> Orchestrator -> Agents -> MCP Servers -> Poster.
"""

from __future__ import annotations

import os
from typing import Any

from opentelemetry import propagate, trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

_INITIALIZED_SERVICES: set[str] = set()


def configure_otel(
    service_name: str,
    *,
    otlp_endpoint: str | None = None,
) -> None:
    """Initialise OpenTelemetry TracerProvider and library instrumentations."""
    if service_name in _INITIALIZED_SERVICES:
        return

    endpoint = otlp_endpoint or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
    resource = Resource.create({"service.name": service_name})
    provider = TracerProvider(resource=resource)

    if endpoint:
        exporter = OTLPSpanExporter(endpoint=f"{endpoint.rstrip('/')}/v1/traces")
        provider.add_span_processor(BatchSpanProcessor(exporter))

    trace.set_tracer_provider(provider)

    # Lazy, idempotent library instrumentations (only for libraries installed in this service)
    try:
        from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

        HTTPXClientInstrumentor().instrument()
    except ImportError:
        pass
    try:
        from opentelemetry.instrumentation.redis import RedisInstrumentor

        RedisInstrumentor().instrument()
    except ImportError:
        pass
    try:
        from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

        SQLAlchemyInstrumentor().instrument()
    except ImportError:
        pass

    _INITIALIZED_SERVICES.add(service_name)


def instrument_fastapi(app: Any) -> None:
    """Instrument a FastAPI application with OpenTelemetry."""
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    FastAPIInstrumentor.instrument_app(app)


def inject_traceparent(carrier: dict[str, Any] | None = None) -> dict[Any, Any]:
    """
    Inject the active W3C ``traceparent`` (and ``tracestate``) headers into
    ``carrier`` (e.g. Redis Stream fields).
    """
    target: dict[Any, Any] = dict(carrier or {})
    propagate.inject(target)
    return target


def extract_trace_context(carrier: dict[Any, Any]) -> Context:
    """
    Extract the W3C ``traceparent`` context from a Redis Stream message
    dictionary (handling bytes or str keys/values).
    """
    normalized: dict[str, str] = {}
    for k, v in carrier.items():
        key = k.decode("utf-8") if isinstance(k, bytes) else str(k)
        val = v.decode("utf-8") if isinstance(v, bytes) else str(v)
        normalized[key] = val
    return propagate.extract(normalized)
