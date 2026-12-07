"""
Configuration for the ReviewMesh Orchestrator worker service.
"""

from __future__ import annotations

import os
import socket
from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def _default_consumer_name() -> str:
    return f"orchestrator-{socket.gethostname()}-{os.getpid()}"


class OrchestratorSettings(BaseSettings):
    """Runtime settings for the Orchestrator worker."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    service_name: str = Field(default="orchestrator")
    log_level: str = Field(default="INFO")
    json_logs: bool = Field(default=True)

    database_url: str = Field(
        default="postgresql+psycopg://reviewmesh:reviewmesh@localhost:5432/reviewmesh",
        description="Async SQLAlchemy connection string.",
    )
    langgraph_schema: str = Field(
        default="langgraph",
        description="PostgreSQL schema dedicated to LangGraph checkpoint tables.",
    )

    redis_url: str = Field(
        default="redis://localhost:6379/0",
        description="Redis connection string.",
    )
    redis_stream_name: str = Field(
        default="reviewmesh:jobs",
        description="Primary Redis Stream consumed by orchestrator workers.",
    )
    redis_dlq_stream_name: str = Field(
        default="reviewmesh:dlq",
        description="Dead-letter Redis Stream for messages failing >= max_retries.",
    )
    redis_consumer_group: str = Field(
        default="reviewmesh:orchestrators",
        description="Redis Stream consumer group name.",
    )
    redis_retry_hash: str = Field(
        default="reviewmesh:retries",
        description="Redis Hash tracking per-message failure counts.",
    )
    consumer_name: str = Field(
        default_factory=_default_consumer_name,
        description="Unique consumer identifier for this worker instance.",
    )

    claim_idle_ms: int = Field(
        default=60_000,
        ge=1_000,
        description="Idle threshold (ms) before XAUTOCLAIM reclaims pending jobs.",
    )
    claim_interval_seconds: float = Field(
        default=15.0,
        ge=0.5,
        description="How often the background claimer polls XAUTOCLAIM.",
    )
    read_block_ms: int = Field(
        default=5_000,
        ge=100,
        description="XREADGROUP block timeout in milliseconds.",
    )
    max_retries: int = Field(
        default=3,
        ge=1,
        description="Maximum failures before moving a message to reviewmesh:dlq.",
    )

    mcp_repo_reader_url: str | None = Field(
        default=None,
        description="Base URL for the mcp-repo-reader service.",
    )
    planner_max_files: int = Field(
        default=30,
        ge=1,
        description="Maximum number of non-ignored files included in a review plan.",
    )
    planner_max_changed_lines: int = Field(
        default=2_000,
        ge=1,
        description="Maximum total changed lines across all files in a review plan.",
    )
    planner_max_chunk_tokens: int = Field(
        default=4_000,
        ge=256,
        description="Target maximum estimated tokens per diff chunk.",
    )
    planner_total_token_budget: int = Field(
        default=32_000,
        ge=1_000,
        description="Total token budget distributed across selected agents.",
    )
    planner_step_budget_per_agent: int = Field(
        default=15,
        ge=1,
        description="Default max reasoning/tool steps per selected agent.",
    )
    planner_total_dollar_budget: float = Field(
        default=0.50,
        ge=0.01,
        description="Total USD budget distributed across selected agents.",
    )

    agent_logic_url: str = Field(
        default="http://agent-logic:8001",
        description="Base URL for the agent-logic service.",
    )
    agent_security_url: str = Field(
        default="http://agent-security:8002",
        description="Base URL for the agent-security service.",
    )
    agent_tests_url: str = Field(
        default="http://agent-tests:8003",
        description="Base URL for the agent-tests service.",
    )
    agent_timeout_seconds: float = Field(
        default=120.0,
        ge=0.01,
        description="Per-agent wall-clock timeout in seconds for fan-out calls.",
    )
    run_max_tokens: int = Field(
        default=32_000,
        ge=1,
        description="Hard per-run token cap across all agents.",
    )
    run_max_cost_usd: float = Field(
        default=0.50,
        ge=0.0001,
        description="Hard per-run USD cost cap across all agents.",
    )


@lru_cache(maxsize=1)
def get_settings() -> OrchestratorSettings:
    """Return cached OrchestratorSettings instance."""
    return OrchestratorSettings()
