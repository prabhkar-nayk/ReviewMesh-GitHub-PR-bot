"""
FastAPI application for the ReviewMesh Security Agent.
"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import shared.metrics as shared_metrics  # noqa: F401
from fastapi import FastAPI, Response, status
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from shared.agent_runtime import (
    analyze_security_deterministically,
    extract_repo_metadata,
    optional_llm_analyze,
)
from shared.logging import (
    bind_trace_context,
    clear_trace_context,
    configure_logging,
    get_logger,
)
from shared.schemas import (
    AgentStatus,
    AgentTaskRequest,
    AgentTaskResponse,
    AgentType,
    Finding,
)
from shared.telemetry import configure_otel, instrument_fastapi

from .prompts import SYSTEM_PROMPT, build_user_prompt

logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
    configure_logging("agent-security")
    configure_otel("agent-security")
    logger.info("agent-security started")
    try:
        yield
    finally:
        logger.info("agent-security stopped")


app = FastAPI(title="ReviewMesh Agent — Security", version="0.1.0", lifespan=lifespan)
instrument_fastapi(app)


@app.get("/healthz", status_code=status.HTTP_200_OK)
async def healthz() -> dict[str, str]:
    return {"status": "ok", "service": "agent-security"}


@app.get("/readyz", status_code=status.HTTP_200_OK)
async def readyz() -> dict[str, str]:
    return {"status": "ready", "service": "agent-security"}


@app.get("/metrics", status_code=status.HTTP_200_OK)
async def metrics() -> Response:
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


async def _fetch_static_analysis_evidence(
    request: AgentTaskRequest,
) -> list[dict[str, Any]]:
    """
    Fetch static-analysis findings from ``mcp-analysis`` as evidence (not
    automatic verdicts).
    """
    mcp_url = os.environ.get("MCP_ANALYSIS_URL")
    file_paths = list(
        dict.fromkeys(
            str(chunk["file"])
            for chunk in request.code_chunks
            if isinstance(chunk, dict) and chunk.get("file")
        )
    )
    if not mcp_url or not file_paths:
        return []

    repo, installation_id = extract_repo_metadata(request)
    if not repo:
        return []

    payload: dict[str, Any] = {
        "analyzers": ["semgrep", "bandit", "ruff", "eslint", "gitleaks"],
        "files": file_paths,
        "repo": repo,
        "head_sha": request.head_sha,
    }
    if installation_id is not None:
        payload["installation_id"] = installation_id

    try:
        async with httpx.AsyncClient(timeout=65.0) as client:
            resp = await client.post(
                f"{mcp_url.rstrip('/')}/tools/run_analysis",
                json=payload,
            )
        resp.raise_for_status()
        raw_findings = resp.json().get("findings") or []
        return [
            Finding.model_validate(item).model_dump(mode="json")
            for item in raw_findings
        ]
    except Exception as exc:
        logger.warning("mcp-analysis evidence fetch failed", error=str(exc))
        return []


@app.post("/analyze", response_model=AgentTaskResponse, status_code=status.HTTP_200_OK)
async def analyze(request: AgentTaskRequest) -> AgentTaskResponse:
    """Analyze diff chunks for security vulnerabilities."""
    bind_trace_context(trace_id=request.trace_id, task_id=str(request.task_id))
    try:
        evidence = await _fetch_static_analysis_evidence(request)
        prompt = build_user_prompt(request)
        if evidence:
            prompt = f"{prompt}\n\nStatic analysis evidence:\n{json.dumps(evidence)}"

        llm_res = await optional_llm_analyze(
            agent=AgentType.security,
            system_prompt=SYSTEM_PROMPT,
            user_prompt=prompt,
        )
        if llm_res is not None:
            findings, tokens_used, cost_usd = llm_res
        else:
            findings = analyze_security_deterministically(request, evidence)
            tokens_used = 0
            cost_usd = 0.0

        logger.info(
            "Completed security analysis",
            chunk_count=len(request.code_chunks),
            evidence_count=len(evidence),
            finding_count=len(findings),
            prompt_chars=len(prompt),
        )
        return AgentTaskResponse(
            task_id=request.task_id,
            agent=AgentType.security,
            status=AgentStatus.completed,
            findings=findings,
            tokens_used=tokens_used,
            cost_usd=cost_usd,
            error=None,
        )
    finally:
        clear_trace_context()
