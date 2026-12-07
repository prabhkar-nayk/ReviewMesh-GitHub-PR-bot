"""0001 initial schema — all 10 ReviewMesh tables

Revision ID: 0001
Revises:
Create Date: 2026-11-29 00:00:00.000000

This migration creates the complete ReviewMesh persistence layer as defined
in Section 7 of the project specification.  It is the single source of truth
for the initial database schema.

Tables created (in dependency order):
  1.  installations
  2.  repositories
  3.  webhook_deliveries
  4.  review_runs
  5.  agent_tasks
  6.  findings
  7.  posted_comments
  8.  feedback
  9.  tool_call_logs
  10. checkpoints
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# ---------------------------------------------------------------------------
# Revision identifiers
# ---------------------------------------------------------------------------
revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# ===========================================================================
# upgrade — create all tables
# ===========================================================================


def upgrade() -> None:
    # -------------------------------------------------------------------
    # 1. installations
    # -------------------------------------------------------------------
    op.create_table(
        "installations",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("installation_id", sa.BigInteger(), nullable=False),
        sa.Column("account_name", sa.String(length=255), nullable=False),
        sa.Column(
            "status", sa.String(length=50), nullable=False, server_default="active"
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_installations"),
        sa.UniqueConstraint("installation_id", name="uq_installations_installation_id"),
    )
    op.create_index(
        "ix_installations_installation_id",
        "installations",
        ["installation_id"],
        unique=True,
    )
    op.create_index(
        "ix_installations_account_name",
        "installations",
        ["account_name"],
    )

    # -------------------------------------------------------------------
    # 2. repositories
    # -------------------------------------------------------------------
    op.create_table(
        "repositories",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("repository_id", sa.BigInteger(), nullable=False),
        sa.Column("installation_id", sa.BigInteger(), nullable=False),
        sa.Column("repository_name", sa.String(length=512), nullable=False),
        sa.Column(
            "pause_state", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
        sa.Column(
            "daily_budget_usd",
            sa.Numeric(precision=10, scale=4),
            nullable=False,
            server_default="5.0",
        ),
        sa.Column(
            "config_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=True
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(
            ["installation_id"],
            ["installations.installation_id"],
            name="fk_repositories_installation_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_repositories"),
        sa.UniqueConstraint("repository_id", name="uq_repositories_repository_id"),
    )
    op.create_index(
        "ix_repositories_repository_id",
        "repositories",
        ["repository_id"],
        unique=True,
    )
    op.create_index(
        "ix_repositories_installation_id",
        "repositories",
        ["installation_id"],
    )
    op.create_index(
        "ix_repositories_repository_name",
        "repositories",
        ["repository_name"],
    )

    # -------------------------------------------------------------------
    # 3. webhook_deliveries  (idempotency table — MOST IMPORTANT)
    #    delivery_id is both the PK and carries an explicit UNIQUE constraint.
    # -------------------------------------------------------------------
    op.create_table(
        "webhook_deliveries",
        sa.Column("delivery_id", sa.String(length=36), nullable=False),
        sa.Column("event_type", sa.String(length=100), nullable=False),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "processing_status",
            sa.String(length=50),
            nullable=False,
            server_default="pending",
        ),
        sa.Column("payload_hash", sa.String(length=64), nullable=False),
        sa.PrimaryKeyConstraint("delivery_id", name="pk_webhook_deliveries"),
        # Explicit UNIQUE in addition to PK — belt-and-braces for idempotency.
        sa.UniqueConstraint("delivery_id", name="uq_webhook_deliveries_delivery_id"),
    )
    op.create_index(
        "ix_webhook_deliveries_event_type",
        "webhook_deliveries",
        ["event_type"],
    )
    op.create_index(
        "ix_webhook_deliveries_processing_status",
        "webhook_deliveries",
        ["processing_status"],
    )
    op.create_index(
        "ix_webhook_deliveries_received_at",
        "webhook_deliveries",
        ["received_at"],
    )

    # -------------------------------------------------------------------
    # 4. review_runs
    # -------------------------------------------------------------------
    op.create_table(
        "review_runs",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("repository_id", sa.BigInteger(), nullable=False),
        sa.Column("pull_request_number", sa.Integer(), nullable=False),
        sa.Column("head_commit_sha", sa.String(length=40), nullable=False),
        sa.Column("trigger", sa.String(length=50), nullable=False),
        sa.Column(
            "status", sa.String(length=50), nullable=False, server_default="queued"
        ),
        sa.Column("trace_id", sa.String(length=128), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("total_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "total_cost_usd",
            sa.Numeric(precision=10, scale=6),
            nullable=False,
            server_default="0.0",
        ),
        sa.ForeignKeyConstraint(
            ["repository_id"],
            ["repositories.repository_id"],
            name="fk_review_runs_repository_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_review_runs"),
    )
    op.create_index("ix_review_runs_repository_id", "review_runs", ["repository_id"])
    op.create_index("ix_review_runs_status", "review_runs", ["status"])
    op.create_index("ix_review_runs_trace_id", "review_runs", ["trace_id"])
    op.create_index(
        "ix_review_runs_repo_pr",
        "review_runs",
        ["repository_id", "pull_request_number"],
    )

    # -------------------------------------------------------------------
    # 5. agent_tasks
    # -------------------------------------------------------------------
    op.create_table(
        "agent_tasks",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("review_run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("agent_name", sa.String(length=50), nullable=False),
        sa.Column(
            "status", sa.String(length=50), nullable=False, server_default="pending"
        ),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column("tokens_used", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "cost_usd",
            sa.Numeric(precision=10, scale=6),
            nullable=False,
            server_default="0.0",
        ),
        sa.Column("error", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(
            ["review_run_id"],
            ["review_runs.id"],
            name="fk_agent_tasks_review_run_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_agent_tasks"),
    )
    op.create_index("ix_agent_tasks_review_run_id", "agent_tasks", ["review_run_id"])
    op.create_index("ix_agent_tasks_status", "agent_tasks", ["status"])
    op.create_index("ix_agent_tasks_agent_name", "agent_tasks", ["agent_name"])

    # -------------------------------------------------------------------
    # 6. findings
    # -------------------------------------------------------------------
    op.create_table(
        "findings",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("review_run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("agent_name", sa.String(length=50), nullable=False),
        sa.Column("file_path", sa.String(length=1024), nullable=False),
        sa.Column("line_start", sa.Integer(), nullable=False),
        sa.Column("line_end", sa.Integer(), nullable=False),
        sa.Column("severity", sa.String(length=20), nullable=False),
        sa.Column("category", sa.String(length=100), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("title", sa.String(length=512), nullable=False),
        sa.Column("explanation", sa.Text(), nullable=False),
        sa.Column(
            "evidence",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default="{}",
        ),
        sa.Column("suggested_fix", sa.Text(), nullable=True),
        sa.Column("state", sa.String(length=20), nullable=True),
        sa.ForeignKeyConstraint(
            ["review_run_id"],
            ["review_runs.id"],
            name="fk_findings_review_run_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_findings"),
    )
    op.create_index("ix_findings_review_run_id", "findings", ["review_run_id"])
    op.create_index("ix_findings_severity", "findings", ["severity"])
    op.create_index("ix_findings_state", "findings", ["state"])
    op.create_index("ix_findings_agent_name", "findings", ["agent_name"])
    op.create_index("ix_findings_file_path", "findings", ["file_path"])

    # -------------------------------------------------------------------
    # 7. posted_comments
    # -------------------------------------------------------------------
    op.create_table(
        "posted_comments",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("finding_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("github_comment_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "posted_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(
            ["finding_id"],
            ["findings.id"],
            name="fk_posted_comments_finding_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_posted_comments"),
        sa.UniqueConstraint(
            "finding_id",
            "github_comment_id",
            name="uq_posted_comments_finding_github",
        ),
    )
    op.create_index("ix_posted_comments_finding_id", "posted_comments", ["finding_id"])

    # -------------------------------------------------------------------
    # 8. feedback
    # -------------------------------------------------------------------
    op.create_table(
        "feedback",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("finding_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("feedback_type", sa.String(length=20), nullable=False),
        sa.Column("reaction", sa.String(length=50), nullable=True),
        sa.Column("reply", sa.Text(), nullable=True),
        sa.Column("user_login", sa.String(length=255), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(
            ["finding_id"],
            ["findings.id"],
            name="fk_feedback_finding_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_feedback"),
    )
    op.create_index("ix_feedback_finding_id", "feedback", ["finding_id"])
    op.create_index("ix_feedback_user_login", "feedback", ["user_login"])
    op.create_index("ix_feedback_feedback_type", "feedback", ["feedback_type"])

    # -------------------------------------------------------------------
    # 9. tool_call_logs
    # -------------------------------------------------------------------
    op.create_table(
        "tool_call_logs",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("review_run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("agent_name", sa.String(length=50), nullable=False),
        sa.Column("tool_name", sa.String(length=100), nullable=False),
        sa.Column("argument_hash", sa.String(length=64), nullable=False),
        sa.Column("outcome", sa.String(length=20), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(
            ["review_run_id"],
            ["review_runs.id"],
            name="fk_tool_call_logs_review_run_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_tool_call_logs"),
    )
    op.create_index(
        "ix_tool_call_logs_review_run_id", "tool_call_logs", ["review_run_id"]
    )
    op.create_index("ix_tool_call_logs_agent_name", "tool_call_logs", ["agent_name"])
    op.create_index("ix_tool_call_logs_tool_name", "tool_call_logs", ["tool_name"])
    op.create_index("ix_tool_call_logs_created_at", "tool_call_logs", ["created_at"])

    # -------------------------------------------------------------------
    # 10. checkpoints
    # -------------------------------------------------------------------
    op.create_table(
        "checkpoints",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("review_run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("stage", sa.String(length=100), nullable=False),
        sa.Column(
            "serialized_state",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(
            ["review_run_id"],
            ["review_runs.id"],
            name="fk_checkpoints_review_run_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_checkpoints"),
    )
    op.create_index("ix_checkpoints_review_run_id", "checkpoints", ["review_run_id"])
    op.create_index("ix_checkpoints_stage", "checkpoints", ["stage"])
    op.create_index(
        "ix_checkpoints_run_stage",
        "checkpoints",
        ["review_run_id", "stage"],
    )


# ===========================================================================
# downgrade — drop all tables in reverse dependency order
# ===========================================================================


def downgrade() -> None:
    # Reverse dependency order to avoid FK violations.
    op.drop_table("checkpoints")
    op.drop_table("tool_call_logs")
    op.drop_table("feedback")
    op.drop_table("posted_comments")
    op.drop_table("findings")
    op.drop_table("agent_tasks")
    op.drop_table("review_runs")
    op.drop_table("webhook_deliveries")
    op.drop_table("repositories")
    op.drop_table("installations")
