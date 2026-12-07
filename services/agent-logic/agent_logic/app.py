"""
FastAPI application for the ReviewMesh Logic Agent.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import shared.metrics as shared_metrics  # noqa: F401
from fastapi import FastAPI, Response, status
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from shared.agent_runtime import (
    analyze_logic_deterministically,
    extract_repo_metadata,
    optional_llm_analyze,
    read_repo_file_via_mcp,
)
from shared.logging import (
    bind_trace_context,
    clear_trace_context,
    configure_logging,
    get_logger,
)
from shared.schemas import AgentStatus, AgentTaskRequest, AgentTaskResponse, AgentType
from shared.telemetry import configure_otel, instrument_fastapi

from .prompts import SYSTEM_PROMPT, build_user_prompt

logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
    configure_logging("agent-logic")
    configure_otel("agent-logic")
    logger.info("agent-logic started")
    try:
        yield
    finally:
        logger.info("agent-logic stopped")


app = FastAPI(title="ReviewMesh Agent — Logic", version="0.1.0", lifespan=lifespan)
instrument_fastapi(app)


@app.get("/healthz", status_code=status.HTTP_200_OK)
async def healthz() -> dict[str, str]:
    return {"status": "ok", "service": "agent-logic"}


@app.get("/readyz", status_code=status.HTTP_200_OK)
async def readyz() -> dict[str, str]:
    return {"status": "ready", "service": "agent-logic"}


@app.get("/metrics", status_code=status.HTTP_200_OK)
async def metrics() -> Response:
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.post("/analyze", response_model=AgentTaskResponse, status_code=status.HTTP_200_OK)
async def analyze(request: AgentTaskRequest) -> AgentTaskResponse:
    """Analyze diff chunks for logic and correctness issues."""
    bind_trace_context(trace_id=request.trace_id, task_id=str(request.task_id))
    try:
        repo, installation_id = extract_repo_metadata(request)
        if repo and request.code_chunks:
            first_file = str((request.code_chunks[0] or {}).get("file") or "")
            if first_file:
                await read_repo_file_via_mcp(
                    repo=repo,
                    ref=request.head_sha,
                    path=first_file,
                    installation_id=installation_id,
                )

        prompt = build_user_prompt(request)
        llm_res = await optional_llm_analyze(
            agent=AgentType.logic,
            system_prompt=SYSTEM_PROMPT,
            user_prompt=prompt,
        )
        if llm_res is not None:
            findings, tokens_used, cost_usd = llm_res
        else:
            findings = analyze_logic_deterministically(request)
            tokens_used = 0
            cost_usd = 0.0

        logger.info(
            "Completed logic analysis",
            chunk_count=len(request.code_chunks),
            finding_count=len(findings),
            prompt_chars=len(prompt),
        )
        return AgentTaskResponse(
            task_id=request.task_id,
            agent=AgentType.logic,
            status=AgentStatus.completed,
            findings=findings,
            tokens_used=tokens_used,
            cost_usd=cost_usd,
            error=None,
        )
    finally:
        clear_trace_context()
