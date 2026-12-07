"""
SQLAlchemy 2.0 ORM models for ReviewMesh.

All 10 tables from Section 7 of the project specification are defined here.
No business logic lives in this file; only column definitions, constraints,
indexes, and relationships.

Conventions
-----------
* UUID primary keys are used for all tables that are referenced across service
  boundaries (findings, review_runs, agent_tasks, checkpoints, etc.).
* Integer auto-increment PKs are used for tables that are only ever accessed
  locally (installations, repositories).
* All timestamps are ``TIMESTAMP WITH TIME ZONE`` (timezone=True) and default
  to ``func.now()`` in UTC.
* JSONB columns (PostgreSQL-specific) are used where the spec says "JSONB".
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _uuid_pk() -> uuid.UUID:
    """Generate a new UUID v4 as a default for primary-key columns."""
    return uuid.uuid4()


# ===========================================================================
# 1. installations
# ===========================================================================


class Installation(Base):
    """
    Represents a GitHub App installation on an account (user or organisation).

    One installation may own many repositories.
    """

    __tablename__ = "installations"

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True, comment="Internal surrogate PK."
    )
    installation_id: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        unique=True,
        index=True,
        comment="GitHub App installation ID — globally unique per GitHub.",
    )
    account_name: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        comment="GitHub login of the account that installed the app.",
    )
    status: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        default="active",
        comment="Lifecycle status: active | suspended | deleted.",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        comment="Row insertion timestamp (UTC).",
    )

    # Relationships
    repositories: Mapped[list[Repository]] = relationship(
        "Repository", back_populates="installation", lazy="select"
    )

    __table_args__ = (Index("ix_installations_account_name", "account_name"),)

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Installation id={self.id} installation_id={self.installation_id}>"


# ===========================================================================
# 2. repositories
# ===========================================================================


class Repository(Base):
    """
    A GitHub repository that ReviewMesh is monitoring.

    ``config_snapshot`` stores a serialised snapshot of the repository's
    .reviewmesh.yml at the time of the last review run, so historical runs
    can be re-evaluated with the config that was active then.
    """

    __tablename__ = "repositories"

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True, comment="Internal surrogate PK."
    )
    repository_id: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        unique=True,
        index=True,
        comment="GitHub repository ID — globally unique per GitHub.",
    )
    installation_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("installations.installation_id", ondelete="CASCADE"),
        nullable=False,
        comment="FK → installations.installation_id.",
    )
    repository_name: Mapped[str] = mapped_column(
        String(512),
        nullable=False,
        comment="Full repository name in owner/repo format.",
    )
    pause_state: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        comment="When True, ReviewMesh skips new review runs for this repo.",
    )
    daily_budget_usd: Mapped[float] = mapped_column(
        Numeric(precision=10, scale=4),
        nullable=False,
        default=5.0,
        comment="Maximum USD spend per calendar day across all runs.",
    )
    config_snapshot: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
        comment="Snapshot of .reviewmesh.yml at last run (parsed JSON).",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        comment="Row insertion timestamp (UTC).",
    )

    # Relationships
    installation: Mapped[Installation] = relationship(
        "Installation", back_populates="repositories", lazy="select"
    )
    review_runs: Mapped[list[ReviewRun]] = relationship(
        "ReviewRun", back_populates="repository", lazy="select"
    )

    __table_args__ = (
        Index("ix_repositories_installation_id", "installation_id"),
        Index("ix_repositories_repository_name", "repository_name"),
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Repository id={self.id} name={self.repository_name!r}>"


# ===========================================================================
# 3. webhook_deliveries  (idempotency table — MOST IMPORTANT)
# ===========================================================================


class WebhookDelivery(Base):
    """
    Idempotency record for every inbound GitHub webhook delivery.

    ``delivery_id`` is the ``X-GitHub-Delivery`` header value (a UUID string)
    that GitHub guarantees is unique per delivery attempt.  It is used as the
    PRIMARY KEY **and** carries a UNIQUE constraint so that duplicate webhook
    deliveries are detected and rejected before any downstream processing
    begins.

    This is the most important table for correctness: without it, a network
    retry could trigger duplicate review runs on the same PR commit.
    """

    __tablename__ = "webhook_deliveries"

    delivery_id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        comment=(
            "X-GitHub-Delivery header value (UUID). "
            "PRIMARY KEY and UNIQUE — prevents duplicate processing."
        ),
    )
    event_type: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        comment="X-GitHub-Event header value, e.g. 'pull_request'.",
    )
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        comment="Timestamp when the webhook was received by the Gateway (UTC).",
    )
    processing_status: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        default="pending",
        comment="Current processing state: pending | processed | failed | duplicate.",
    )
    payload_hash: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        comment="SHA-256 hex digest of the raw webhook payload for integrity checks.",
    )

    __table_args__ = (
        # Explicit UNIQUE constraint in addition to being the PK — belt-and-braces.
        UniqueConstraint("delivery_id", name="uq_webhook_deliveries_delivery_id"),
        Index("ix_webhook_deliveries_event_type", "event_type"),
        Index("ix_webhook_deliveries_processing_status", "processing_status"),
        Index("ix_webhook_deliveries_received_at", "received_at"),
    )

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<WebhookDelivery delivery_id={self.delivery_id!r} "
            f"status={self.processing_status!r}>"
        )


# ===========================================================================
# 4. review_runs
# ===========================================================================


class ReviewRun(Base):
    """
    A single end-to-end review run triggered for a pull request.

    One ReviewRun spawns N AgentTask rows (one per enabled agent type).
    """

    __tablename__ = "review_runs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=_uuid_pk,
        comment="Stable UUID PK — shared across service boundaries.",
    )
    repository_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("repositories.repository_id", ondelete="CASCADE"),
        nullable=False,
        comment="FK → repositories.repository_id.",
    )
    pull_request_number: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="GitHub pull-request number within the repository.",
    )
    head_commit_sha: Mapped[str] = mapped_column(
        String(40),
        nullable=False,
        comment="Full 40-character Git SHA of the PR head commit.",
    )
    trigger: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        comment="What triggered this run: webhook_opened | webhook_synchronize | manual.",
    )
    status: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        default="queued",
        comment="Run lifecycle status: queued | running | completed | failed | cancelled.",
    )
    trace_id: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
        comment="OpenTelemetry trace ID for distributed tracing correlation.",
    )
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="Timestamp when the run transitioned to 'running' (UTC).",
    )
    ended_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="Timestamp when the run reached a terminal state (UTC).",
    )
    total_tokens: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        comment="Aggregate LLM tokens consumed across all agent tasks.",
    )
    total_cost_usd: Mapped[float] = mapped_column(
        Numeric(precision=10, scale=6),
        nullable=False,
        default=0.0,
        comment="Aggregate USD cost across all agent tasks.",
    )

    # Relationships
    repository: Mapped[Repository] = relationship(
        "Repository", back_populates="review_runs", lazy="select"
    )
    agent_tasks: Mapped[list[AgentTask]] = relationship(
        "AgentTask",
        back_populates="review_run",
        lazy="select",
        cascade="all, delete-orphan",
    )
    findings: Mapped[list[Finding]] = relationship(
        "Finding",
        back_populates="review_run",
        lazy="select",
        cascade="all, delete-orphan",
    )
    tool_call_logs: Mapped[list[ToolCallLog]] = relationship(
        "ToolCallLog",
        back_populates="review_run",
        lazy="select",
        cascade="all, delete-orphan",
    )
    checkpoints: Mapped[list[Checkpoint]] = relationship(
        "Checkpoint",
        back_populates="review_run",
        lazy="select",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        Index("ix_review_runs_repository_id", "repository_id"),
        Index("ix_review_runs_status", "status"),
        Index("ix_review_runs_trace_id", "trace_id"),
        Index(
            "ix_review_runs_repo_pr",
            "repository_id",
            "pull_request_number",
        ),
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<ReviewRun id={self.id} pr={self.pull_request_number} status={self.status!r}>"


# ===========================================================================
# 5. agent_tasks
# ===========================================================================


class AgentTask(Base):
    """
    One agent's execution within a ReviewRun.

    For every enabled agent type (logic, security, tests) a separate row is
    created so that resource usage and errors can be tracked independently.
    """

    __tablename__ = "agent_tasks"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=_uuid_pk,
        comment="Stable UUID PK.",
    )
    review_run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("review_runs.id", ondelete="CASCADE"),
        nullable=False,
        comment="FK → review_runs.id.",
    )
    agent_name: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        comment="Agent type: logic | security | tests.",
    )
    status: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        default="pending",
        comment="Task lifecycle: pending | running | completed | failed | timed_out.",
    )
    latency_ms: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        comment="Wall-clock latency from task start to terminal state (milliseconds).",
    )
    tokens_used: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        comment="LLM tokens consumed by this agent task.",
    )
    cost_usd: Mapped[float] = mapped_column(
        Numeric(precision=10, scale=6),
        nullable=False,
        default=0.0,
        comment="USD cost for this agent task.",
    )
    error: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="Error message if status is failed or timed_out.",
    )

    # Relationships
    review_run: Mapped[ReviewRun] = relationship(
        "ReviewRun", back_populates="agent_tasks", lazy="select"
    )

    __table_args__ = (
        Index("ix_agent_tasks_review_run_id", "review_run_id"),
        Index("ix_agent_tasks_status", "status"),
        Index("ix_agent_tasks_agent_name", "agent_name"),
    )

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<AgentTask id={self.id} agent={self.agent_name!r} status={self.status!r}>"
        )


# ===========================================================================
# 6. findings
# ===========================================================================


class Finding(Base):
    """
    A single code-review finding produced by an agent task.

    ``evidence`` is a free-form JSONB blob so agents can include arbitrary
    structured context (AST nodes, related snippets, etc.) without schema
    migrations.
    """

    __tablename__ = "findings"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=_uuid_pk,
        comment="Stable UUID PK — also used as the finding_id in Pydantic schemas.",
    )
    review_run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("review_runs.id", ondelete="CASCADE"),
        nullable=False,
        comment="FK → review_runs.id.",
    )
    agent_name: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        comment="Agent type that produced this finding.",
    )
    file_path: Mapped[str] = mapped_column(
        String(1024),
        nullable=False,
        comment="Repo-relative path of the affected file.",
    )
    line_start: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="First affected line (1-indexed).",
    )
    line_end: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="Last affected line (1-indexed).",
    )
    severity: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        comment="Severity label: critical | high | medium | low | info.",
    )
    category: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        comment="Short category slug, e.g. 'sql-injection'.",
    )
    confidence: Mapped[float] = mapped_column(
        Float,
        nullable=False,
        comment="Model confidence score (0.0 – 1.0).",
    )
    title: Mapped[str] = mapped_column(
        String(512),
        nullable=False,
        comment="One-line human-readable finding title.",
    )
    explanation: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="Full markdown explanation.",
    )
    evidence: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        comment="Arbitrary structured evidence blob.",
    )
    suggested_fix: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="Optional remediation guidance or code fix.",
    )
    state: Mapped[str | None] = mapped_column(
        String(20),
        nullable=True,
        comment="Post-aggregation state: posted | dropped | dismissed.",
    )

    # Relationships
    review_run: Mapped[ReviewRun] = relationship(
        "ReviewRun", back_populates="findings", lazy="select"
    )
    posted_comments: Mapped[list[PostedComment]] = relationship(
        "PostedComment",
        back_populates="finding",
        lazy="select",
        cascade="all, delete-orphan",
    )
    feedback: Mapped[list[Feedback]] = relationship(
        "Feedback",
        back_populates="finding",
        lazy="select",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        Index("ix_findings_review_run_id", "review_run_id"),
        Index("ix_findings_severity", "severity"),
        Index("ix_findings_state", "state"),
        Index("ix_findings_agent_name", "agent_name"),
        Index("ix_findings_file_path", "file_path"),
    )

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<Finding id={self.id} severity={self.severity!r} "
            f"file={self.file_path!r} lines={self.line_start}-{self.line_end}>"
        )


# ===========================================================================
# 7. posted_comments
# ===========================================================================


class PostedComment(Base):
    """
    Tracks GitHub review comments that were successfully posted for a finding.

    One finding may result in multiple posted comments if the PR is re-reviewed
    after a force-push (though the Poster service should deduplicate).
    """

    __tablename__ = "posted_comments"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=_uuid_pk,
        comment="Internal UUID PK.",
    )
    finding_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("findings.id", ondelete="CASCADE"),
        nullable=False,
        comment="FK → findings.id.",
    )
    github_comment_id: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        comment="GitHub's internal comment ID returned by the REST API.",
    )
    posted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        comment="Timestamp when the comment was successfully posted (UTC).",
    )

    # Relationships
    finding: Mapped[Finding] = relationship(
        "Finding", back_populates="posted_comments", lazy="select"
    )

    __table_args__ = (
        Index("ix_posted_comments_finding_id", "finding_id"),
        UniqueConstraint(
            "finding_id", "github_comment_id", name="uq_posted_comments_finding_github"
        ),
    )

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<PostedComment id={self.id} github_comment_id={self.github_comment_id}>"
        )


# ===========================================================================
# 8. feedback
# ===========================================================================


class Feedback(Base):
    """
    Developer feedback on a posted finding, captured from GitHub events.

    ``feedback_type`` distinguishes between a 👍/👎 reaction and a text reply.
    ``reaction`` and ``reply`` are mutually exclusive in practice but both are
    stored to allow the Evaluation Harness to correlate them.
    """

    __tablename__ = "feedback"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=_uuid_pk,
        comment="Internal UUID PK.",
    )
    finding_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("findings.id", ondelete="CASCADE"),
        nullable=False,
        comment="FK → findings.id.",
    )
    feedback_type: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        comment="Type of feedback: reaction | reply.",
    )
    reaction: Mapped[str | None] = mapped_column(
        String(50),
        nullable=True,
        comment="GitHub reaction content, e.g. '+1', '-1', 'confused'.",
    )
    reply: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="Text of a reply comment left on the finding's review comment.",
    )
    user_login: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        comment="GitHub login of the user who left the feedback.",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        comment="Timestamp when the feedback event was received (UTC).",
    )

    # Relationships
    finding: Mapped[Finding] = relationship(
        "Finding", back_populates="feedback", lazy="select"
    )

    __table_args__ = (
        Index("ix_feedback_finding_id", "finding_id"),
        Index("ix_feedback_user_login", "user_login"),
        Index("ix_feedback_feedback_type", "feedback_type"),
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Feedback id={self.id} type={self.feedback_type!r} user={self.user_login!r}>"


# ===========================================================================
# 9. tool_call_logs
# ===========================================================================


class ToolCallLog(Base):
    """
    Audit log for every MCP tool call made during a review run.

    ``argument_hash`` is a SHA-256 of the serialised tool arguments so that
    identical repeated calls can be identified without storing potentially
    large payloads.
    """

    __tablename__ = "tool_call_logs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=_uuid_pk,
        comment="Internal UUID PK.",
    )
    review_run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("review_runs.id", ondelete="CASCADE"),
        nullable=False,
        comment="FK → review_runs.id.",
    )
    agent_name: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        comment="Agent that made this tool call.",
    )
    tool_name: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        comment="Name of the MCP tool that was called.",
    )
    argument_hash: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        comment="SHA-256 hex digest of the serialised tool arguments.",
    )
    outcome: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        comment="Call outcome: success | error | timeout.",
    )
    latency_ms: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        comment="Tool call round-trip latency in milliseconds.",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        comment="Timestamp when the tool call was initiated (UTC).",
    )

    # Relationships
    review_run: Mapped[ReviewRun] = relationship(
        "ReviewRun", back_populates="tool_call_logs", lazy="select"
    )

    __table_args__ = (
        Index("ix_tool_call_logs_review_run_id", "review_run_id"),
        Index("ix_tool_call_logs_agent_name", "agent_name"),
        Index("ix_tool_call_logs_tool_name", "tool_name"),
        Index("ix_tool_call_logs_created_at", "created_at"),
    )

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<ToolCallLog id={self.id} tool={self.tool_name!r} "
            f"outcome={self.outcome!r}>"
        )


# ===========================================================================
# 10. checkpoints
# ===========================================================================


class Checkpoint(Base):
    """
    LangGraph worker recovery checkpoint.

    Serialised graph state is stored here so that a crashed worker can resume
    from the last checkpoint rather than restarting from scratch.  One
    ReviewRun may have multiple checkpoints at different ``stage`` values.
    """

    __tablename__ = "checkpoints"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=_uuid_pk,
        comment="Internal UUID PK.",
    )
    review_run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("review_runs.id", ondelete="CASCADE"),
        nullable=False,
        comment="FK → review_runs.id.",
    )
    stage: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        comment="Named graph stage at which the checkpoint was saved.",
    )
    serialized_state: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        comment="Full serialised LangGraph state as a JSONB blob.",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        comment="Timestamp when this checkpoint was written (UTC).",
    )

    # Relationships
    review_run: Mapped[ReviewRun] = relationship(
        "ReviewRun", back_populates="checkpoints", lazy="select"
    )

    __table_args__ = (
        Index("ix_checkpoints_review_run_id", "review_run_id"),
        Index("ix_checkpoints_stage", "stage"),
        # Composite: quickly find the latest checkpoint for a run+stage
        Index("ix_checkpoints_run_stage", "review_run_id", "stage"),
    )

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<Checkpoint id={self.id} run={self.review_run_id} stage={self.stage!r}>"
        )
