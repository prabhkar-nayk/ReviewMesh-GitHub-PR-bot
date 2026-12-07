"""
Developer feedback capture for ReviewMesh.

Captures:
  1. Replies to posted inline review comments (``pull_request_review_comment``
     with ``in_reply_to_id`` matching ``posted_comments.github_comment_id``).
  2. ``+1`` / ``-1`` reactions on posted comments (both via webhook or
     lightweight polling of the GitHub Reactions API).
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import httpx
from shared.db.models import Feedback, PostedComment
from shared.logging import get_logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger(__name__)

TRACKED_REACTIONS = frozenset({"+1", "-1"})


async def record_reply_feedback(
    session: AsyncSession,
    *,
    in_reply_to_id: int,
    reply_body: str,
    user_login: str,
) -> bool:
    """
    Store a reply comment in ``feedback`` if ``in_reply_to_id`` matches a
    ``PostedComment.github_comment_id``.
    """
    stmt = select(PostedComment.finding_id).where(
        PostedComment.github_comment_id == in_reply_to_id
    )
    finding_id = (await session.execute(stmt)).scalar_one_or_none()
    if finding_id is None:
        return False

    session.add(
        Feedback(
            id=uuid4(),
            finding_id=finding_id,
            feedback_type="reply",
            reaction=None,
            reply=reply_body,
            user_login=user_login,
        )
    )
    await session.flush()
    return True


async def record_reaction_feedback(
    session: AsyncSession,
    *,
    github_comment_id: int,
    reaction: str,
    user_login: str,
) -> bool:
    """
    Store a ``+1`` or ``-1`` reaction in ``feedback`` if ``github_comment_id``
    matches a ``PostedComment`` and isn't already recorded for ``user_login``.
    """
    if reaction not in TRACKED_REACTIONS:
        return False

    stmt = select(PostedComment.finding_id).where(
        PostedComment.github_comment_id == github_comment_id
    )
    finding_id = (await session.execute(stmt)).scalar_one_or_none()
    if finding_id is None:
        return False

    dup_stmt = select(Feedback.id).where(
        Feedback.finding_id == finding_id,
        Feedback.feedback_type == "reaction",
        Feedback.reaction == reaction,
        Feedback.user_login == user_login,
    )
    if (await session.execute(dup_stmt)).scalar_one_or_none() is not None:
        return False

    session.add(
        Feedback(
            id=uuid4(),
            finding_id=finding_id,
            feedback_type="reaction",
            reaction=reaction,
            reply=None,
            user_login=user_login,
        )
    )
    await session.flush()
    return True


async def poll_comment_reactions(
    session: AsyncSession,
    *,
    repo_full_name: str,
    github_comment_id: int,
    token: str,
    api_base_url: str = "https://api.github.com",
) -> int:
    """
    Lightweight polling helper fetching ``+1``/``-1`` reactions for a posted
    review comment from GitHub's Reactions API and persisting new rows.
    """
    url = (
        f"{api_base_url.rstrip('/')}/repos/{repo_full_name}"
        f"/pulls/comments/{github_comment_id}/reactions"
    )
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    async with httpx.AsyncClient(timeout=5.0) as client:
        resp = await client.get(url, headers=headers)
    if resp.status_code != 200:
        logger.warning(
            "Failed polling comment reactions",
            repo=repo_full_name,
            comment_id=github_comment_id,
            status_code=resp.status_code,
        )
        return 0

    inserted = 0
    items: list[dict[str, Any]] = resp.json()
    for item in items:
        content = str(item.get("content") or "")
        user_login = str((item.get("user") or {}).get("login") or "")
        if not user_login:
            continue
        if await record_reaction_feedback(
            session,
            github_comment_id=github_comment_id,
            reaction=content,
            user_login=user_login,
        ):
            inserted += 1
    return inserted
