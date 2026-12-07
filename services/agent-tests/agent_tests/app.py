"""
FastAPI application for the ReviewMesh Tests Agent.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import PurePosixPath

import shared.metrics as shared_metrics  # noqa: F401
from fastapi import FastAPI, Response, status
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from shared.agent_runtime import (
    analyze_tests_deterministically,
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
    configure_logging("agent-tests")
    configure_otel("agent-tests")
    logger.info("agent-tests started")
    try:
        yield
    finally:
        logger.info("agent-tests stopped")


app = FastAPI(title="ReviewMesh Agent — Tests", version="0.1.0", lifespan=lifespan)
instrument_fastapi(app)


@app.get("/healthz", status_code=status.HTTP_200_OK)
async def healthz() -> dict[str, str]:
    return {"status": "ok", "service": "agent-tests"}


@app.get("/readyz", status_code=status.HTTP_200_OK)
async def readyz() -> dict[str, str]:
    return {"status": "ready", "service": "agent-tests"}


@app.get("/metrics", status_code=status.HTTP_200_OK)
async def metrics() -> Response:
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.post("/analyze", response_model=AgentTaskResponse, status_code=status.HTTP_200_OK)
async def analyze(request: AgentTaskRequest) -> AgentTaskResponse:
    """Analyze diff chunks for missing/weak test coverage and propose test cases."""
    bind_trace_context(trace_id=request.trace_id, task_id=str(request.task_id))
    try:
        repo, installation_id = extract_repo_metadata(request)
        has_existing_test_file = False
        if repo and request.code_chunks:
            first_file = str((request.code_chunks[0] or {}).get("file") or "")
            if first_file:
                stem = PurePosixPath(first_file).stem
                content = await read_repo_file_via_mcp(
                    repo=repo,
                    ref=request.head_sha,
                    path=f"tests/test_{stem}.py",
                    installation_id=installation_id,
                )
                has_existing_test_file = content is not None

        prompt = build_user_prompt(request)
        llm_res = await optional_llm_analyze(
            agent=AgentType.tests,
            system_prompt=SYSTEM_PROMPT,
            user_prompt=prompt,
        )
        if llm_res is not None:
            findings, tokens_used, cost_usd = llm_res
        else:
            findings = analyze_tests_deterministically(
                request,
                has_existing_test_file=has_existing_test_file,
            )
            tokens_used = 0
            cost_usd = 0.0

        logger.info(
            "Completed test-coverage analysis",
            chunk_count=len(request.code_chunks),
            finding_count=len(findings),
            prompt_chars=len(prompt),
        )
        return AgentTaskResponse(
            task_id=request.task_id,
            agent=AgentType.tests,
            status=AgentStatus.completed,
            findings=findings,
            tokens_used=tokens_used,
            cost_usd=cost_usd,
            error=None,
        )
    finally:
        clear_trace_context()
