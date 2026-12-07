"""
FastAPI application for the ReviewMesh Gateway service.

Responsibilities:
1. Verify GitHub webhook HMAC-SHA256 signatures.
2. Enforce webhook delivery idempotency via PostgreSQL ``webhook_deliveries``.
3. Filter unsupported/ignored webhook events without retrying.
4. Enqueue accepted events onto Redis Streams for the Orchestrator.
5. Expose ``/health`` and ``/ready`` endpoints for container orchestration.
"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

import shared.metrics as shared_metrics  # noqa: F401
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response, status
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from redis.asyncio import Redis
from shared.constants import (
    PR_TRIGGER_ACTIONS,
    PROCESSING_STATUS_FAILED,
    PROCESSING_STATUS_PROCESSED,
    SUPPORTED_WEBHOOK_EVENTS,
    WEBHOOK_EVENT_PR,
    WEBHOOK_EVENT_PR_REVIEW_COMMENT,
)
from shared.db.migrate import ensure_database_migrated
from shared.db.repositories import ensure_installation_and_repository
from shared.db.session import close_engine, get_async_session, get_engine, init_engine
from shared.logging import (
    bind_trace_context,
    clear_trace_context,
    configure_logging,
    get_logger,
)
from shared.telemetry import configure_otel, instrument_fastapi
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .admin import GLOBAL_PAUSE_REDIS_KEY
from .admin import router as admin_router
from .commands import (
    GitHubCollaboratorPermissionChecker,
    PermissionChecker,
    is_pr_issue_comment,
    parse_comment_command,
)
from .config import GatewaySettings, get_settings
from .feedback import record_reply_feedback
from .idempotency import (
    is_repository_paused,
    record_webhook_delivery,
    update_delivery_status,
)
from .metrics import WEBHOOK_DURATION_SECONDS, WEBHOOK_REQUESTS_TOTAL
from .queue import enqueue_webhook_event
from .security import compute_payload_hash, verify_github_signature

logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Initialise logging, PostgreSQL engine, and Redis client on startup."""
    settings = get_settings()
    configure_logging(
        settings.service_name,
        log_level=settings.log_level,
        json_logs=settings.json_logs,
    )
    configure_otel(settings.service_name)
    await ensure_database_migrated(settings.database_url, raise_on_error=False)
    init_engine(settings.database_url)
    redis_client = Redis.from_url(settings.redis_url, decode_responses=False)
    app.state.redis = redis_client

    logger.info("Gateway started", redis_stream=settings.redis_stream_name)
    try:
        yield
    finally:
        await redis_client.aclose()
        await close_engine()
        logger.info("Gateway stopped")


app = FastAPI(
    title="ReviewMesh Gateway",
    version="0.1.0",
    lifespan=lifespan,
)
instrument_fastapi(app)
app.include_router(admin_router)


async def _db_session_dep() -> AsyncIterator[AsyncSession]:
    """Yield an async database session for FastAPI endpoints."""
    async with get_async_session() as session:
        yield session


def get_permission_checker(
    settings: GatewaySettings = Depends(get_settings),
) -> PermissionChecker:
    """Return the GitHub collaborator permission checker."""
    return GitHubCollaboratorPermissionChecker(token=settings.github_api_token)


def _is_bot_account(account: dict[str, Any] | None) -> bool:
    """Return True if a GitHub user/sender object represents a bot account."""
    if not isinstance(account, dict):
        return False
    if account.get("type") == "Bot":
        return True
    login = account.get("login")
    return isinstance(login, str) and login.endswith("[bot]")


def _get_ignore_reason(event_type: str, payload: dict[str, Any]) -> str | None:
    """
    Return a short reason string if the webhook should be ignored, else None.

    Filters out unsupported events, unsupported PR actions, draft PRs, and
    bot-authored events.
    """
    if _is_bot_account(payload.get("sender")):
        return "bot_author"

    if event_type == "issue_comment":
        if not is_pr_issue_comment(payload):
            return "non_pr_issue_comment"
        comment_body = (payload.get("comment") or {}).get("body")
        if parse_comment_command(comment_body) is None:
            return "no_command"
        return None

    if event_type not in SUPPORTED_WEBHOOK_EVENTS:
        return "unsupported_event"

    if event_type == WEBHOOK_EVENT_PR:
        if payload.get("action") not in PR_TRIGGER_ACTIONS:
            return "unsupported_action"
        pull_request = payload.get("pull_request") or {}
        if pull_request.get("draft") is True:
            return "draft_pr"
        if _is_bot_account(pull_request.get("user")):
            return "bot_author"

    return None


async def _is_globally_paused(redis_client: Redis, settings: GatewaySettings) -> bool:
    """Check static settings and dynamic Redis kill-switch for global pause."""
    if settings.global_pause:
        return True
    try:
        raw_val = await redis_client.get(GLOBAL_PAUSE_REDIS_KEY)
    except Exception:
        return False
    if raw_val is None:
        return False
    val = raw_val.decode("utf-8") if isinstance(raw_val, bytes) else raw_val
    return val.strip().lower() in {"1", "true", "yes", "on"}


@app.get("/healthz", status_code=status.HTTP_200_OK)
@app.get("/health", status_code=status.HTTP_200_OK, include_in_schema=False)
async def health() -> dict[str, str]:
    """Liveness probe."""
    return {"status": "ok", "service": "gateway"}


@app.get("/readyz", status_code=status.HTTP_200_OK)
@app.get("/ready", status_code=status.HTTP_200_OK, include_in_schema=False)
async def ready(request: Request) -> dict[str, str]:
    """Readiness probe checking PostgreSQL and Redis connectivity."""
    try:
        engine = get_engine()
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception as exc:
        logger.error("Database readiness check failed", error=str(exc))
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database unavailable",
        ) from exc

    try:
        redis_client: Redis = request.app.state.redis
        await redis_client.ping()
    except Exception as exc:
        logger.error("Redis readiness check failed", error=str(exc))
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Redis unavailable",
        ) from exc

    return {"status": "ready"}


@app.get("/metrics", status_code=status.HTTP_200_OK)
async def metrics() -> Response:
    """Prometheus metrics exposition endpoint."""
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.post("/webhooks/github")
async def github_webhook(
    request: Request,
    response: Response,
    x_github_delivery: str | None = Header(default=None, alias="X-GitHub-Delivery"),
    x_github_event: str | None = Header(default=None, alias="X-GitHub-Event"),
    x_hub_signature_256: str | None = Header(default=None, alias="X-Hub-Signature-256"),
    x_request_id: str | None = Header(default=None, alias="X-Request-ID"),
    settings: GatewaySettings = Depends(get_settings),
    session: AsyncSession = Depends(_db_session_dep),
    permission_checker: PermissionChecker = Depends(get_permission_checker),
) -> dict[str, str]:
    """
    Receive, verify, deduplicate, and enqueue inbound GitHub App webhooks.
    """
    trace_id = x_request_id or uuid4().hex
    started = time.perf_counter()
    outcome = "error"
    event_label = x_github_event or "unknown"
    bind_trace_context(
        trace_id=trace_id,
        delivery_id=x_github_delivery,
        event_type=x_github_event,
    )
    try:
        raw_body = await request.body()

        if not verify_github_signature(
            raw_body, x_hub_signature_256, settings.github_webhook_secret
        ):
            outcome = "unauthorized"
            logger.warning("Rejected webhook with invalid signature")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid webhook signature",
            )

        if not x_github_delivery or not x_github_event:
            outcome = "bad_request"
            logger.warning("Rejected webhook missing required GitHub headers")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Missing X-GitHub-Delivery or X-GitHub-Event header",
            )

        try:
            payload: dict[str, Any] = json.loads(raw_body)
        except json.JSONDecodeError as exc:
            outcome = "bad_request"
            logger.warning("Rejected webhook with malformed JSON payload")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid JSON payload",
            ) from exc

        if not isinstance(payload, dict):
            outcome = "bad_request"
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Webhook payload must be a JSON object",
            )

        payload_hash = compute_payload_hash(raw_body)
        is_new_delivery = await record_webhook_delivery(
            session,
            delivery_id=x_github_delivery,
            event_type=x_github_event,
            payload_hash=payload_hash,
        )

        if not is_new_delivery:
            outcome = "duplicate"
            logger.info("Duplicate webhook delivery ignored")
            response.status_code = status.HTTP_200_OK
            return {
                "status": "duplicate",
                "delivery_id": x_github_delivery,
                "trace_id": trace_id,
            }

        ignore_reason = _get_ignore_reason(x_github_event, payload)
        if ignore_reason is not None:
            outcome = "ignored"
            await update_delivery_status(
                session,
                delivery_id=x_github_delivery,
                processing_status=PROCESSING_STATUS_PROCESSED,
            )
            logger.info(
                "Ignored webhook event",
                reason=ignore_reason,
                action=payload.get("action"),
            )
            response.status_code = status.HTTP_200_OK
            return {
                "status": "ignored",
                "reason": ignore_reason,
                "delivery_id": x_github_delivery,
                "trace_id": trace_id,
            }

        if (
            x_github_event == WEBHOOK_EVENT_PR_REVIEW_COMMENT
            and payload.get("action") == "created"
        ):
            comment = payload.get("comment") or {}
            in_reply_to = comment.get("in_reply_to_id")
            if isinstance(in_reply_to, int):
                user_login = str((comment.get("user") or {}).get("login") or "")
                await record_reply_feedback(
                    session,
                    in_reply_to_id=in_reply_to,
                    reply_body=str(comment.get("body") or ""),
                    user_login=user_login,
                )

        if x_github_event == "issue_comment":
            comment = payload.get("comment") or {}
            parsed_cmd = parse_comment_command(comment.get("body"))
            sender_login = str((payload.get("sender") or {}).get("login") or "")
            repo_full_name = str(
                (payload.get("repository") or {}).get("full_name") or ""
            )
            inst_id = (payload.get("installation") or {}).get("id")
            allowed = await permission_checker.has_write_or_admin(
                repo_full_name=repo_full_name,
                username=sender_login,
                installation_id=inst_id if isinstance(inst_id, int) else None,
            )
            if not allowed:
                outcome = "ignored"
                await update_delivery_status(
                    session,
                    delivery_id=x_github_delivery,
                    processing_status=PROCESSING_STATUS_PROCESSED,
                )
                logger.info(
                    "Silently ignored command from unauthorized commenter",
                    username=sender_login,
                    repo=repo_full_name,
                )
                response.status_code = status.HTTP_200_OK
                return {
                    "status": "ignored",
                    "reason": "unauthorized_commenter",
                    "delivery_id": x_github_delivery,
                    "trace_id": trace_id,
                }
            if parsed_cmd is not None:
                payload["_command"] = parsed_cmd.name
                payload["_command_arg"] = parsed_cmd.arg

        redis_client: Redis = request.app.state.redis
        if await _is_globally_paused(redis_client, settings):
            outcome = "paused"
            await update_delivery_status(
                session,
                delivery_id=x_github_delivery,
                processing_status=PROCESSING_STATUS_PROCESSED,
            )
            logger.info("Skipped webhook due to global pause flag")
            response.status_code = status.HTTP_200_OK
            return {
                "status": "paused",
                "reason": "global_pause",
                "delivery_id": x_github_delivery,
                "trace_id": trace_id,
            }

        repo_obj = payload.get("repository") or {}
        inst_obj = payload.get("installation") or {}
        repository_id = repo_obj.get("id")
        if isinstance(repository_id, int):
            repo_full_name = str(repo_obj.get("full_name") or "")
            inst_id = inst_obj.get("id")
            owner_login = (repo_obj.get("owner") or {}).get("login")
            if repo_full_name:
                await ensure_installation_and_repository(
                    session,
                    repository_id=repository_id,
                    repository_name=repo_full_name,
                    installation_id=inst_id if isinstance(inst_id, int) else None,
                    account_name=str(owner_login) if owner_login else None,
                )
            if await is_repository_paused(session, repository_id=repository_id):
                outcome = "paused"
                await update_delivery_status(
                    session,
                    delivery_id=x_github_delivery,
                    processing_status=PROCESSING_STATUS_PROCESSED,
                )
                logger.info(
                    "Skipped webhook due to repository pause flag",
                    repository_id=repository_id,
                )
                response.status_code = status.HTTP_200_OK
                return {
                    "status": "paused",
                    "reason": "repo_paused",
                    "delivery_id": x_github_delivery,
                    "trace_id": trace_id,
                }

        try:
            stream_entry_id = await enqueue_webhook_event(
                redis_client,
                stream_name=settings.redis_stream_name,
                delivery_id=x_github_delivery,
                event_type=x_github_event,
                trace_id=trace_id,
                payload=payload,
            )
        except Exception as exc:
            outcome = "enqueue_failed"
            await update_delivery_status(
                session,
                delivery_id=x_github_delivery,
                processing_status=PROCESSING_STATUS_FAILED,
            )
            logger.error("Failed to enqueue webhook event to Redis", error=str(exc))
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Failed to enqueue webhook event",
            ) from exc

        await update_delivery_status(
            session,
            delivery_id=x_github_delivery,
            processing_status=PROCESSING_STATUS_PROCESSED,
        )
        outcome = "accepted"
        logger.info(
            "Webhook event accepted and enqueued",
            stream_entry_id=stream_entry_id,
            action=payload.get("action"),
        )
        response.status_code = status.HTTP_202_ACCEPTED
        return {
            "status": "accepted",
            "delivery_id": x_github_delivery,
            "trace_id": trace_id,
            "stream_entry_id": stream_entry_id,
        }
    finally:
        WEBHOOK_REQUESTS_TOTAL.labels(event_type=event_label, outcome=outcome).inc()
        WEBHOOK_DURATION_SECONDS.labels(outcome=outcome).observe(
            time.perf_counter() - started
        )
        clear_trace_context()
