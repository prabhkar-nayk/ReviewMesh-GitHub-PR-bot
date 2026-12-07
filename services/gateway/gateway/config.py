"""
Configuration for the ReviewMesh Gateway service.

Reads settings from environment variables (and optionally a ``.env`` file
during local development).
"""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class GatewaySettings(BaseSettings):
    """Runtime settings for the Gateway FastAPI application."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    service_name: str = Field(default="gateway")
    log_level: str = Field(default="INFO")
    json_logs: bool = Field(default=True)

    database_url: str = Field(
        default="postgresql+psycopg://reviewmesh:reviewmesh@localhost:5432/reviewmesh",
        description="Async SQLAlchemy connection string.",
    )
    redis_url: str = Field(
        default="redis://localhost:6379/0",
        description="Redis connection string for webhook event queueing.",
    )
    redis_stream_name: str = Field(
        default="reviewmesh:jobs",
        description="Redis Stream key where accepted webhook jobs are published.",
    )
    global_pause: bool = Field(
        default=False,
        description="Global kill-switch; when True, no new review jobs are enqueued.",
    )
    admin_api_token: str | None = Field(
        default=None,
        description="Bearer token required for /admin/* endpoints.",
    )

    github_webhook_secret: str = Field(
        ...,
        min_length=1,
        description="Shared HMAC-SHA256 secret configured on the GitHub App.",
    )
    github_app_id: str | None = Field(
        default=None,
        description="GitHub App ID (informational / health metadata).",
    )
    github_private_key_path: str | None = Field(
        default=None,
        description="Path to the GitHub App private key PEM file.",
    )
    github_api_token: str | None = Field(
        default=None,
        description="GitHub API token used for collaborator permission checks and reaction polling.",
    )


@lru_cache(maxsize=1)
def get_settings() -> GatewaySettings:
    """Return cached GatewaySettings instance."""
    return GatewaySettings()  # type: ignore[call-arg]
