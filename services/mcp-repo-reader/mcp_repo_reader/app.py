"""
FastAPI application for the ReviewMesh Read-Only Repo Reader MCP Server.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import shared.metrics as shared_metrics  # noqa: F401
from fastapi import FastAPI, HTTPException, Response, status
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, ConfigDict
from shared.github_client import GitHubAppClient
from shared.logging import configure_logging, get_logger
from shared.telemetry import configure_otel, instrument_fastapi

logger = get_logger(__name__)

_github_client: GitHubAppClient | None = None


def get_github_client() -> GitHubAppClient:
    """Return a cached ``GitHubAppClient`` configured from environment variables."""
    global _github_client
    if _github_client is None:
        _github_client = GitHubAppClient()
    return _github_client


class ReadFileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str
    ref: str
    path: str
    installation_id: int | None = None


class ReadFileResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str
    ref: str
    path: str
    content: str | None = None


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
    configure_logging("mcp-repo-reader")
    configure_otel("mcp-repo-reader")
    logger.info("mcp-repo-reader started")
    try:
        yield
    finally:
        logger.info("mcp-repo-reader stopped")


app = FastAPI(title="ReviewMesh MCP Repo Reader", version="0.1.0", lifespan=lifespan)
instrument_fastapi(app)


@app.get("/healthz", status_code=status.HTTP_200_OK)
async def healthz() -> dict[str, str]:
    return {"status": "ok", "service": "mcp-repo-reader"}


@app.get("/readyz", status_code=status.HTTP_200_OK)
async def readyz() -> dict[str, str]:
    return {"status": "ready", "service": "mcp-repo-reader"}


@app.get("/metrics", status_code=status.HTTP_200_OK)
async def metrics() -> Response:
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.post("/tools/read_file", response_model=ReadFileResponse)
async def read_file(request: ReadFileRequest) -> ReadFileResponse:
    """Read a file at a pinned ref via the GitHub App installation client."""
    client = get_github_client()
    if not client.is_configured:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"File {request.path!r} not found at {request.ref}",
        )

    try:
        content = await client.get_file_content(
            repo=request.repo,
            ref=request.ref,
            path=request.path,
            installation_id=request.installation_id,
        )
    except Exception as exc:
        logger.warning(
            "GitHub file read failed",
            repo=request.repo,
            ref=request.ref,
            path=request.path,
            error=str(exc),
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Failed reading {request.path!r} from GitHub: {exc}",
        ) from exc

    if content is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"File {request.path!r} not found at {request.ref}",
        )

    return ReadFileResponse(
        repo=request.repo,
        ref=request.ref,
        path=request.path,
        content=content,
    )
