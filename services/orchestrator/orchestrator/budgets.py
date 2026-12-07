"""
Per-run and per-repository daily budget enforcement for ReviewMesh.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from shared.db.models import Repository, ReviewRun
from shared.logging import get_logger
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .config import OrchestratorSettings

logger = get_logger(__name__)


@dataclass(frozen=True)
class BudgetCheckResult:
    """Outcome of a per-run token/cost cap check."""

    exceeded: bool
    total_tokens: int
    total_cost_usd: float
    notice: str | None = None


def check_run_budget(
    agent_results: dict[str, dict[str, Any]],
    settings: OrchestratorSettings,
) -> BudgetCheckResult:
    """Check whether aggregate agent spend/tokens exceed per-run caps."""
    total_tokens = 0
    total_cost = 0.0
    for res in agent_results.values():
        total_tokens += int(res.get("tokens_used") or 0)
        total_cost += float(res.get("cost_usd") or 0.0)

    if total_cost > settings.run_max_cost_usd:
        notice = (
            f"Run halted cleanly: spend ${total_cost:.4f} exceeded per-run cap "
            f"${settings.run_max_cost_usd:.4f}."
        )
        return BudgetCheckResult(
            exceeded=True,
            total_tokens=total_tokens,
            total_cost_usd=round(total_cost, 6),
            notice=notice,
        )

    if total_tokens > settings.run_max_tokens:
        notice = (
            f"Run halted cleanly: {total_tokens} tokens exceeded per-run cap "
            f"{settings.run_max_tokens} tokens."
        )
        return BudgetCheckResult(
            exceeded=True,
            total_tokens=total_tokens,
            total_cost_usd=round(total_cost, 6),
            notice=notice,
        )

    return BudgetCheckResult(
        exceeded=False,
        total_tokens=total_tokens,
        total_cost_usd=round(total_cost, 6),
        notice=None,
    )


async def record_run_usage_and_check_daily_cap(
    session: AsyncSession,
    *,
    review_run_id: UUID,
    repository_id: int,
    total_tokens: int,
    total_cost_usd: float,
) -> str | None:
    """
    Persist run token/cost totals and check per-repository daily spend in Postgres.

    If today's cumulative spend meets or exceeds ``repositories.daily_budget_usd``,
    automatically sets ``repositories.pause_state = True`` and returns a notice
    string.
    """
    await session.execute(
        update(ReviewRun)
        .where(ReviewRun.id == review_run_id)
        .values(total_tokens=total_tokens, total_cost_usd=total_cost_usd)
    )

    today_start_utc = datetime.now(UTC).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    daily_spend_stmt = select(
        func.coalesce(func.sum(ReviewRun.total_cost_usd), 0)
    ).where(
        ReviewRun.repository_id == repository_id,
        ReviewRun.started_at >= today_start_utc,
    )
    daily_spend = float((await session.execute(daily_spend_stmt)).scalar_one() or 0.0)

    budget_stmt = select(Repository.daily_budget_usd, Repository.pause_state).where(
        Repository.repository_id == repository_id
    )
    row = (await session.execute(budget_stmt)).first()
    if row is None:
        return None

    daily_budget = float(row.daily_budget_usd)
    if daily_spend >= daily_budget:
        await session.execute(
            update(Repository)
            .where(Repository.repository_id == repository_id)
            .values(pause_state=True)
        )
        notice = (
            f"Repository daily budget (${daily_budget:.4f}) reached "
            f"(today's spend: ${daily_spend:.4f}); repository paused automatically."
        )
        logger.warning(
            "Repository hit daily budget cap; paused automatically",
            repository_id=repository_id,
            daily_spend=daily_spend,
            daily_budget=daily_budget,
        )
        return notice

    return None
