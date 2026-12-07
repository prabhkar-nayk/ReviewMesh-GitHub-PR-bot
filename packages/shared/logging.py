"""
Structured JSON logging for ReviewMesh using structlog.

Every log entry includes:
  - timestamp (ISO 8601, UTC)
  - level
  - service
  - trace_id
  - event (the log message)

Secret Redaction
----------------
A custom structlog processor scans all string values in the log event dict
and replaces sensitive patterns with ``[REDACTED]``.  Patterns covered:

  * GitHub personal access tokens (``ghp_…``, ``github_pat_…``)
  * Bearer authorization headers/values
  * OpenAI-style API keys (``sk-…``)
  * JWT tokens (three Base64Url segments separated by dots)
  * PEM private keys (``-----BEGIN … KEY-----`` blocks)
  * Generic ``Authorization: …`` header values

Usage
-----
Call ``configure_logging(service_name)`` once at application startup::

    from shared.logging import configure_logging, get_logger

    configure_logging("gateway")
    logger = get_logger(__name__)
    logger.info("Server started", port=8000)

Then bind contextual fields for a request lifetime::

    log = logger.bind(trace_id="abc123", repository_id=42)
    log.info("Processing webhook")

"""

from __future__ import annotations

import logging
import re
import sys
from typing import Any

import structlog
from structlog.types import EventDict, WrappedLogger

# ---------------------------------------------------------------------------
# Redaction patterns
# ---------------------------------------------------------------------------

_REDACT_PATTERNS: list[re.Pattern[str]] = [
    # GitHub personal access tokens
    re.compile(r"ghp_[A-Za-z0-9]{36,}", re.IGNORECASE),
    re.compile(r"github_pat_[A-Za-z0-9_]{36,}", re.IGNORECASE),
    # Bearer tokens (captures the whole "Bearer <token>" string)
    re.compile(r"Bearer\s+[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE),
    # OpenAI-style API keys
    re.compile(r"sk-[A-Za-z0-9]{20,}", re.IGNORECASE),
    # JWT tokens: three Base64Url segments (header.payload.signature)
    re.compile(r"eyJ[A-Za-z0-9\-_]+\.[A-Za-z0-9\-_]+\.[A-Za-z0-9\-_]*"),
    # PEM private key blocks
    re.compile(
        r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----[\s\S]*?-----END (?:RSA |EC |OPENSSH )?PRIVATE KEY-----",
        re.MULTILINE,
    ),
    # Generic Authorization header value  (Authorization: <anything>)
    re.compile(r"(?i)(Authorization:\s*)(\S+(?:\s+\S+)*)", re.IGNORECASE),
    # Postgres DSN with credentials  postgresql://user:pass@host/db
    re.compile(
        r"postgresql(?:\+\w+)?://[^:]+:[^@]+@",
        re.IGNORECASE,
    ),
]

_PLACEHOLDER = "[REDACTED]"


def _redact_string(value: str) -> str:
    """Apply all redaction patterns to a single string value."""
    for pattern in _REDACT_PATTERNS:
        # For the Authorization header pattern we keep the key name but redact the value.
        if "Authorization" in pattern.pattern:
            value = pattern.sub(r"\1" + _PLACEHOLDER, value)
        # For postgres DSN, replace credentials but keep the rest of the URL.
        elif "postgresql" in pattern.pattern:
            value = pattern.sub("postgresql://[REDACTED]:[REDACTED]@", value)
        else:
            value = pattern.sub(_PLACEHOLDER, value)
    return value


def _redact_value(value: Any) -> Any:
    """Recursively redact secrets from any log value."""
    if isinstance(value, str):
        return _redact_string(value)
    if isinstance(value, dict):
        return {k: _redact_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        redacted = [_redact_value(item) for item in value]
        return type(value)(redacted)
    return value


def redact_secrets_processor(
    logger: WrappedLogger,
    method: str,
    event_dict: EventDict,
) -> EventDict:
    """
    Structlog processor that redacts secrets from every log event.

    Walks the entire event dictionary recursively.  Operates on copies so
    that the original event data is never mutated.
    """
    return {key: _redact_value(value) for key, value in event_dict.items()}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def configure_logging(
    service_name: str,
    *,
    log_level: str = "INFO",
    json_logs: bool = True,
) -> None:
    """
    Configure structlog for the given service.

    Parameters
    ----------
    service_name:
        Short identifier for the service, e.g. ``"gateway"`` or
        ``"agent-logic"``.  Included in every log entry as the ``service``
        field.
    log_level:
        Minimum log level to emit.  Defaults to ``"INFO"``.
    json_logs:
        When ``True`` (default), emits JSON-formatted logs suitable for
        log aggregation pipelines (Datadog, Cloud Logging, etc.).
        Set to ``False`` during local development for human-readable output.
    """
    shared_processors: list[Any] = [
        # Inject the service name into every event.
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True, key="timestamp"),
        # Always include service name.
        _make_service_injector(service_name),
        # Redact secrets BEFORE any serialisation.
        redact_secrets_processor,
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
    ]

    if json_logs:
        renderer: Any = structlog.processors.JSONRenderer()
    else:
        renderer = structlog.dev.ConsoleRenderer(colors=True)

    structlog.configure(
        processors=[
            *shared_processors,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    formatter = structlog.stdlib.ProcessorFormatter(
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            renderer,
        ],
        foreign_pre_chain=shared_processors,
    )

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)

    root_logger = logging.getLogger()
    root_logger.handlers = [handler]
    root_logger.setLevel(log_level.upper())

    # Silence noisy third-party loggers in production.
    for noisy in ("urllib3", "httpx", "httpcore", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    """
    Return a structlog bound logger.

    Parameters
    ----------
    name:
        Logger name, typically ``__name__``.  When ``None``, the root logger
        is returned.

    Example
    -------
    ::

        logger = get_logger(__name__)
        logger.info("Webhook received", delivery_id="abc-123")
    """
    return structlog.get_logger(name)


def bind_trace_context(trace_id: str, **extra: Any) -> None:
    """
    Bind ``trace_id`` and optional extra fields to the current
    async-context-var context so that all subsequent log calls within the
    same request automatically include them.

    Call at the top of each request handler or background task::

        bind_trace_context(trace_id=request.headers["X-Trace-Id"])

    Clear at the end of the request with::

        structlog.contextvars.clear_contextvars()
    """
    structlog.contextvars.bind_contextvars(trace_id=trace_id, **extra)


def clear_trace_context() -> None:
    """Clear all structlog context variables for the current async context."""
    structlog.contextvars.clear_contextvars()


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------


def _make_service_injector(service_name: str):
    """Return a processor that injects the fixed ``service`` field."""

    def _inject_service(
        logger: WrappedLogger,
        method: str,
        event_dict: EventDict,
    ) -> EventDict:
        event_dict.setdefault("service", service_name)
        return event_dict

    return _inject_service
