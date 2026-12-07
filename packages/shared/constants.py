"""
Shared constants for ReviewMesh.

This module centralises all project-wide literal values so that every service
imports from a single authoritative source rather than duplicating magic strings.
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# Versioning
# ---------------------------------------------------------------------------

SCHEMA_VERSION: int = 1
"""Current .reviewmesh.yml config schema version."""

# ---------------------------------------------------------------------------
# Agent identifiers  (must match AgentType enum values in schemas.py)
# ---------------------------------------------------------------------------

AGENT_LOGIC: str = "logic"
AGENT_SECURITY: str = "security"
AGENT_TESTS: str = "tests"

ALL_AGENT_TYPES: tuple[str, ...] = (AGENT_LOGIC, AGENT_SECURITY, AGENT_TESTS)

# ---------------------------------------------------------------------------
# Severity ordering  (ascending risk — higher index = higher severity)
# ---------------------------------------------------------------------------

SEVERITY_ORDER: dict[str, int] = {
    "info": 0,
    "low": 1,
    "medium": 2,
    "high": 3,
    "critical": 4,
}

# ---------------------------------------------------------------------------
# Default budget / limit values
# ---------------------------------------------------------------------------

DEFAULT_MAX_INLINE_COMMENTS: int = 10
DEFAULT_MIN_SEVERITY: str = "medium"
DEFAULT_TOKEN_BUDGET: int = 32_000
DEFAULT_TOOL_BUDGET: int = 50
DEFAULT_TIMEOUT_SECONDS: int = 300  # 5 minutes per agent task
DEFAULT_DAILY_BUDGET_USD: float = 5.00

# ---------------------------------------------------------------------------
# Webhook / delivery constants
# ---------------------------------------------------------------------------

WEBHOOK_EVENT_PR: str = "pull_request"
WEBHOOK_EVENT_PR_REVIEW: str = "pull_request_review"
WEBHOOK_EVENT_PR_REVIEW_COMMENT: str = "pull_request_review_comment"

SUPPORTED_WEBHOOK_EVENTS: frozenset[str] = frozenset(
    {WEBHOOK_EVENT_PR, WEBHOOK_EVENT_PR_REVIEW, WEBHOOK_EVENT_PR_REVIEW_COMMENT}
)

# Actions inside a pull_request event that should trigger a review run
PR_TRIGGER_ACTIONS: frozenset[str] = frozenset({"opened", "synchronize", "reopened"})

# ---------------------------------------------------------------------------
# Processing / status literals
# ---------------------------------------------------------------------------

PROCESSING_STATUS_PENDING: str = "pending"
PROCESSING_STATUS_PROCESSED: str = "processed"
PROCESSING_STATUS_FAILED: str = "failed"
PROCESSING_STATUS_DUPLICATE: str = "duplicate"

# ---------------------------------------------------------------------------
# Logging field names
# ---------------------------------------------------------------------------

LOG_FIELD_TRACE_ID: str = "trace_id"
LOG_FIELD_SERVICE: str = "service"
LOG_FIELD_AGENT: str = "agent"
LOG_FIELD_RUN_ID: str = "run_id"
LOG_FIELD_TASK_ID: str = "task_id"

# ---------------------------------------------------------------------------
# Confidence thresholds
# ---------------------------------------------------------------------------

CONFIDENCE_MIN: float = 0.0
CONFIDENCE_MAX: float = 1.0
CONFIDENCE_HIGH_THRESHOLD: float = 0.80
CONFIDENCE_MEDIUM_THRESHOLD: float = 0.50

# ---------------------------------------------------------------------------
# RepoConfig limits
# ---------------------------------------------------------------------------

MAX_INLINE_COMMENTS_LOWER: int = 1
MAX_INLINE_COMMENTS_UPPER: int = 50
GUIDELINE_MAX_LENGTH: int = 5_000
