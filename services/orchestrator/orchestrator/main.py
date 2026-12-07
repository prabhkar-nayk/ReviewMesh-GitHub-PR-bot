"""
Entrypoint for the ReviewMesh Orchestrator worker service.
"""

from __future__ import annotations

import asyncio
import signal

import shared.metrics as shared_metrics  # noqa: F401
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from prometheus_client import start_http_server
from redis.asyncio import Redis
from shared.db.migrate import ensure_database_migrated
from shared.db.session import close_engine, init_engine
from shared.logging import configure_logging, get_logger
from shared.telemetry import configure_otel

from .config import OrchestratorSettings, get_settings
from .consumer import claimer_loop, consume_loop, ensure_consumer_group
from .graph import build_review_graph
from .recovery import ensure_langgraph_schema, to_psycopg_conn_string

logger = get_logger(__name__)


async def run_worker(settings: OrchestratorSettings | None = None) -> None:
    """Initialise DB, LangGraph AsyncPostgresSaver, Redis, and run worker loops."""
    cfg = settings or get_settings()
    configure_logging(
        cfg.service_name,
        log_level=cfg.log_level,
        json_logs=cfg.json_logs,
    )
    configure_otel(cfg.service_name)
    start_http_server(8080)
    await ensure_database_migrated(cfg.database_url)
    init_engine(cfg.database_url)

    await ensure_langgraph_schema(cfg.database_url, cfg.langgraph_schema)
    pg_conn_str = to_psycopg_conn_string(cfg.database_url, cfg.langgraph_schema)

    redis_client = Redis.from_url(cfg.redis_url, decode_responses=False)
    stop_event = asyncio.Event()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            # Signal handlers via loop are not supported on Windows event loops.
            pass

    try:
        async with AsyncPostgresSaver.from_conn_string(pg_conn_str) as checkpointer:
            await checkpointer.setup()
            graph = build_review_graph(checkpointer=checkpointer)

            await ensure_consumer_group(
                redis_client,
                stream_name=cfg.redis_stream_name,
                group_name=cfg.redis_consumer_group,
            )

            logger.info(
                "Orchestrator worker ready",
                consumer=cfg.consumer_name,
                langgraph_schema=cfg.langgraph_schema,
            )

            await asyncio.gather(
                consume_loop(redis_client, graph, cfg, stop_event),
                claimer_loop(redis_client, graph, cfg, stop_event),
            )
    finally:
        await redis_client.aclose()
        await close_engine()
        logger.info("Orchestrator worker stopped")


def main() -> None:
    """CLI entrypoint."""
    asyncio.run(run_worker())


if __name__ == "__main__":
    main()
