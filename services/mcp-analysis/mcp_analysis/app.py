"""
FastAPI MCP server for sandboxed static analysis (``services/mcp-analysis``).

Exposes ``run_analysis(analyzers, files)`` via ``POST /tools/run_analysis``,
returning parsed ``shared.schemas.Finding`` objects as evidence (never
automatic verdicts).
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

import shared.metrics as shared_metrics  # noqa: F401
from fastapi import Depends, FastAPI, HTTPException, Response, status
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, ConfigDict, Field
from shared.logging import configure_logging, get_logger
from shared.schemas import Finding
from shared.telemetry import configure_otel, instrument_fastapi

from .config import AnalysisSettings, get_settings
from .parsers import parse_analyzer_outputs
from .sandbox import DockerSandboxRunner, KubernetesSandboxRunner, fetch_target_files

logger = get_logger(__name__)

VALID_ANALYZERS = frozenset({"semgrep", "bandit", "ruff", "eslint", "gitleaks"})


class RunAnalysisRequest(BaseModel):
    """Input contract for ``run_analysis(analyzers, files)``."""

    model_config = ConfigDict(extra="forbid")

    analyzers: list[str] = Field(
        default_factory=lambda: ["semgrep", "bandit", "ruff", "eslint", "gitleaks"],
        min_length=1,
    )
    files: list[str] | dict[str, str] = Field(
        ...,
        description="Either a {path: content} map or list of repo-relative paths.",
    )
    repo: str | None = Field(default=None)
    head_sha: str | None = Field(default=None)
    installation_id: int | None = Field(default=None)


class RunAnalysisResponse(BaseModel):
    """Output contract returning static-analysis findings as evidence."""

    model_config = ConfigDict(extra="forbid")

    findings: list[Finding] = Field(default_factory=list)
    tool_statuses: dict[str, Any] = Field(default_factory=dict)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
    settings = get_settings()
    configure_logging(
        settings.service_name,
        log_level=settings.log_level,
        json_logs=settings.json_logs,
    )
    configure_otel(settings.service_name)
    logger.info("mcp-analysis started", backend=settings.sandbox_backend)
    try:
        yield
    finally:
        logger.info("mcp-analysis stopped")


app = FastAPI(title="ReviewMesh MCP Analysis", version="0.1.0", lifespan=lifespan)
instrument_fastapi(app)


def _get_runner(settings: AnalysisSettings):
    if settings.sandbox_backend == "kubernetes":
        return KubernetesSandboxRunner(settings)
    return DockerSandboxRunner(settings)


@app.get("/healthz", status_code=status.HTTP_200_OK)
async def healthz() -> dict[str, str]:
    return {"status": "ok", "service": "mcp-analysis"}


@app.get("/readyz", status_code=status.HTTP_200_OK)
async def readyz() -> dict[str, str]:
    return {"status": "ready", "service": "mcp-analysis"}


@app.get("/metrics", status_code=status.HTTP_200_OK)
async def metrics() -> Response:
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.post("/tools/run_analysis", response_model=RunAnalysisResponse)
async def run_analysis(
    request: RunAnalysisRequest,
    settings: AnalysisSettings = Depends(get_settings),
) -> RunAnalysisResponse:
    """
    Execute requested static analyzers inside an offline ephemeral sandbox
    and return parsed ``Finding`` objects as evidence.
    """
    unknown = [a for a in request.analyzers if a not in VALID_ANALYZERS]
    if unknown:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported analyzers: {unknown}",
        )

    try:
        target_files = await fetch_target_files(
            files=request.files,
            repo=request.repo,
            ref=request.head_sha,
            mcp_repo_reader_url=settings.mcp_repo_reader_url,
            installation_id=request.installation_id,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc

    if not target_files:
        return RunAnalysisResponse(findings=[], tool_statuses={})

    runner = _get_runner(settings)
    raw_outputs = await runner.run(
        analyzers=request.analyzers,
        target_files=target_files,
    )
    findings = parse_analyzer_outputs(raw_outputs)
    tool_statuses = {
        k: {
            "ok": bool(v.get("ok", True)) if isinstance(v, dict) else False,
            "count": len(v.get("results") or []) if isinstance(v, dict) else 0,
        }
        for k, v in raw_outputs.items()
    }
    return RunAnalysisResponse(findings=findings, tool_statuses=tool_statuses)
