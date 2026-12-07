"""
Pydantic v2 shared schemas / contracts for ReviewMesh.

These models form the stable API surface that all services — Gateway,
Orchestrator, Agents, MCP servers, Aggregator, Poster, and the Evaluation
Harness — depend on.  Do NOT add business logic here; only data shapes and
validation rules belong in this file.

Appendix C of the project specification is the authoritative reference.
"""

from __future__ import annotations

from enum import Enum
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .constants import (
    CONFIDENCE_MAX,
    CONFIDENCE_MIN,
    DEFAULT_MAX_INLINE_COMMENTS,
    DEFAULT_TIMEOUT_SECONDS,
    DEFAULT_TOKEN_BUDGET,
    DEFAULT_TOOL_BUDGET,
    GUIDELINE_MAX_LENGTH,
    MAX_INLINE_COMMENTS_LOWER,
    MAX_INLINE_COMMENTS_UPPER,
    SCHEMA_VERSION,
)

# ===========================================================================
# Enumerations
# ===========================================================================


class Severity(str, Enum):
    """Risk severity of a code review finding."""

    critical = "critical"
    high = "high"
    medium = "medium"
    low = "low"
    info = "info"


class FindingState(str, Enum):
    """Lifecycle state of a finding after post-processing."""

    posted = "posted"
    dropped = "dropped"
    dismissed = "dismissed"


class RunStatus(str, Enum):
    """Execution status of a full review run."""

    queued = "queued"
    running = "running"
    completed = "completed"
    failed = "failed"
    cancelled = "cancelled"


class AgentStatus(str, Enum):
    """Execution status of an individual agent task."""

    pending = "pending"
    running = "running"
    completed = "completed"
    failed = "failed"
    timed_out = "timed_out"


class AgentType(str, Enum):
    """The functional role of a ReviewMesh agent."""

    logic = "logic"
    security = "security"
    tests = "tests"


# ===========================================================================
# Finding  (Appendix C)
# ===========================================================================


class Finding(BaseModel):
    """
    A single code-review finding produced by an agent.

    ``finding_id`` is optional on creation (the DB generates one) and
    populated on reads.
    """

    model_config = ConfigDict(extra="forbid")

    finding_id: UUID | None = Field(
        default_factory=uuid4,
        description="Stable identifier assigned at creation; None before persistence.",
    )
    agent: AgentType = Field(..., description="Agent that produced this finding.")
    file: str = Field(..., description="Repo-relative path of the affected file.")
    line_start: int = Field(
        ..., ge=1, description="First affected line (1-indexed, inclusive)."
    )
    line_end: int = Field(..., description="Last affected line (1-indexed, inclusive).")
    severity: Severity = Field(..., description="Risk severity classification.")
    category: str = Field(
        ...,
        min_length=1,
        description="Short category label, e.g. 'sql-injection', 'unused-import'.",
    )
    confidence: float = Field(
        ...,
        ge=CONFIDENCE_MIN,
        le=CONFIDENCE_MAX,
        description="Model confidence in this finding (0.0 – 1.0).",
    )
    title: str = Field(..., min_length=1, description="One-line human-readable title.")
    explanation: str = Field(
        ..., min_length=1, description="Full markdown explanation of the finding."
    )
    evidence: dict[str, Any] = Field(
        default_factory=dict,
        description="Arbitrary structured evidence (code snippets, AST nodes, etc.).",
    )
    suggested_fix: str | None = Field(
        default=None,
        description="Optional suggested code fix or remediation guidance.",
    )
    state: FindingState | None = Field(
        default=None,
        description="Post-processing state; None until aggregation completes.",
    )

    @model_validator(mode="after")
    def _line_range_valid(self) -> Finding:
        """Ensure line_end >= line_start."""
        if self.line_end < self.line_start:
            raise ValueError(
                f"line_end ({self.line_end}) must be >= line_start ({self.line_start})"
            )
        return self


# ===========================================================================
# Agent Task Request
# ===========================================================================


class AgentTaskRequest(BaseModel):
    """
    Message sent from the Orchestrator to an Agent worker.

    Contains everything the agent needs to perform its analysis without
    reaching back to the Orchestrator for additional context.
    """

    model_config = ConfigDict(extra="forbid")

    task_id: UUID = Field(
        default_factory=uuid4, description="Unique identifier for this task invocation."
    )
    repository_id: int = Field(
        ..., description="Internal ReviewMesh repository ID (FK to repositories table)."
    )
    pull_request_number: int = Field(
        ..., ge=1, description="GitHub pull-request number."
    )
    agent: AgentType = Field(..., description="Which agent should process this task.")
    head_sha: str = Field(
        ...,
        min_length=40,
        max_length=40,
        description="Full 40-char Git commit SHA of the PR head.",
    )
    code_chunks: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Pre-fetched code diff/chunks for the agent to analyse.",
    )
    context_references: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Additional context objects (test files, dependency graphs, etc.).",
    )
    token_budget: int = Field(
        default=DEFAULT_TOKEN_BUDGET,
        ge=1,
        description="Maximum LLM tokens the agent may consume.",
    )
    tool_budget: int = Field(
        default=DEFAULT_TOOL_BUDGET,
        ge=1,
        description="Maximum number of MCP tool calls the agent may make.",
    )
    timeout_seconds: int = Field(
        default=DEFAULT_TIMEOUT_SECONDS,
        ge=1,
        description="Wall-clock timeout for the entire agent task.",
    )
    trace_id: str = Field(
        ...,
        min_length=1,
        description="OpenTelemetry-compatible trace ID for distributed tracing.",
    )


# ===========================================================================
# Agent Task Response
# ===========================================================================


class AgentTaskResponse(BaseModel):
    """
    Message returned from an Agent worker to the Orchestrator.

    Carries findings and resource-usage telemetry.
    """

    model_config = ConfigDict(extra="forbid")

    task_id: UUID = Field(
        ..., description="Must match the originating AgentTaskRequest."
    )
    agent: AgentType = Field(..., description="Agent that produced this response.")
    status: AgentStatus = Field(..., description="Terminal status of the task.")
    findings: list[Finding] = Field(
        default_factory=list,
        description="Ordered list of findings; empty on failure or timeout.",
    )
    tokens_used: int = Field(default=0, ge=0, description="Total LLM tokens consumed.")
    cost_usd: float = Field(
        default=0.0, ge=0.0, description="Estimated USD cost of LLM calls."
    )
    error: str | None = Field(
        default=None,
        description="Human-readable error message if status is failed or timed_out.",
    )


# ===========================================================================
# Repo Config  (.reviewmesh.yml representation)
# ===========================================================================


class AgentToggles(BaseModel):
    """Per-agent enable flags from .reviewmesh.yml."""

    model_config = ConfigDict(extra="forbid")

    logic: bool = True
    security: bool = True
    tests: bool = True


class ReviewLimits(BaseModel):
    """
    Hard limits applied during the aggregation and posting phases.

    max_inline_comments caps GitHub inline review comments per run.
    min_severity filters out findings below the configured threshold.
    """

    model_config = ConfigDict(extra="forbid")

    max_inline_comments: int = Field(
        default=DEFAULT_MAX_INLINE_COMMENTS,
        ge=MAX_INLINE_COMMENTS_LOWER,
        le=MAX_INLINE_COMMENTS_UPPER,
        description=f"Maximum inline PR comments per run ({MAX_INLINE_COMMENTS_LOWER}–{MAX_INLINE_COMMENTS_UPPER}).",
    )
    min_severity: Severity = Field(
        default=Severity.medium,
        description="Findings below this severity are dropped before posting.",
    )


class RepoConfig(BaseModel):
    """
    Parsed representation of a repository's .reviewmesh.yml configuration.

    ``version`` is pinned to the current SCHEMA_VERSION.  Any unknown field
    causes a validation error (extra='forbid') so that typos in the YAML are
    caught early.
    """

    model_config = ConfigDict(extra="forbid")

    version: int = Field(
        default=SCHEMA_VERSION,
        description="Config schema version; must equal the current schema version.",
    )
    agents: AgentToggles = Field(
        default_factory=AgentToggles,
        description="Enable/disable individual agent types.",
    )
    ignore: list[str] = Field(
        default_factory=list,
        description="Glob patterns for paths to exclude from analysis.",
    )
    limits: ReviewLimits = Field(
        default_factory=ReviewLimits,
        description="Budget and severity limits for a review run.",
    )
    guidelines: str = Field(
        default="",
        max_length=GUIDELINE_MAX_LENGTH,
        description=(
            "Free-text coding guidelines injected into agent prompts "
            f"(max {GUIDELINE_MAX_LENGTH} characters)."
        ),
    )

    @field_validator("version")
    @classmethod
    def _version_supported(cls, v: int) -> int:
        if v != SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported config version {v!r}; expected {SCHEMA_VERSION}."
            )
        return v
