"""
Configuration for the ReviewMesh Sandboxed Analysis MCP Server.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class AnalysisSettings(BaseSettings):
    """Runtime settings for mcp-analysis."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    service_name: str = Field(default="mcp-analysis")
    log_level: str = Field(default="INFO")
    json_logs: bool = Field(default=True)

    sandbox_backend: Literal["docker", "kubernetes"] = Field(
        default="docker",
        description="Sandbox execution backend ('docker' for local compose, 'kubernetes' for M3).",
    )
    analyzer_image: str = Field(
        default="reviewmesh-analyzer:dev",
        description="Offline analyzer container image.",
    )
    mcp_repo_reader_url: str | None = Field(
        default=None,
        description="Base URL for mcp-repo-reader used to fetch target files.",
    )
    sandbox_timeout_seconds: int = Field(
        default=60,
        ge=5,
        description="Maximum execution time for the ephemeral analyzer container/job.",
    )
    sandbox_memory_limit: str = Field(
        default="512m",
        description="Memory limit for local Docker sandbox.",
    )
    sandbox_nano_cpus: int = Field(
        default=1_000_000_000,
        ge=100_000_000,
        description="CPU quota in nano-CPUs (1e9 == 1 vCPU).",
    )
    k8s_namespace: str = Field(
        default="reviewmesh",
        description="Kubernetes namespace for ephemeral analysis Jobs.",
    )
    sandbox_shared_dir: str | None = Field(
        default=None,
        description="Shared directory backed by a Docker volume for sibling analyzer mounts.",
    )


@lru_cache(maxsize=1)
def get_settings() -> AnalysisSettings:
    """Return cached AnalysisSettings instance."""
    return AnalysisSettings()
