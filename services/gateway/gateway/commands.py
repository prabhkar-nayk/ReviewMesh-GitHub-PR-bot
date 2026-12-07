"""
PR comment command parser and GitHub Collaborators permission verifier.

Supported commands on ``issue_comment`` events (PR conversations):
  - ``/review``
  - ``/review security`` (or ``/review logic``, ``/review tests``)
  - ``/explain <id>``
  - ``/dismiss <id>``
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Protocol

import httpx
from shared.logging import get_logger

logger = get_logger(__name__)

_ALLOWED_PERMISSIONS = frozenset({"write", "admin", "maintain"})

_REVIEW_RE = re.compile(r"^/review(?:\s+(logic|security|tests))?\s*$", re.IGNORECASE)
_EXPLAIN_RE = re.compile(r"^/explain\s+(\S+)\s*$", re.IGNORECASE)
_DISMISS_RE = re.compile(r"^/dismiss\s+(\S+)\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class ParsedCommand:
    """Normalized representation of a slash command in a PR comment."""

    name: str  # "review" | "explain" | "dismiss"
    arg: str | None = None


def parse_comment_command(body: str | None) -> ParsedCommand | None:
    """
    Parse the first matching ReviewMesh command from a comment body.

    Returns ``None`` if the comment does not contain a supported command.
    """
    if not body:
        return None
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line.startswith("/"):
            continue
        if m := _REVIEW_RE.match(line):
            agent_scope = m.group(1).lower() if m.group(1) else None
            return ParsedCommand(name="review", arg=agent_scope)
        if m := _EXPLAIN_RE.match(line):
            return ParsedCommand(name="explain", arg=m.group(1))
        if m := _DISMISS_RE.match(line):
            return ParsedCommand(name="dismiss", arg=m.group(1))
    return None


class PermissionChecker(Protocol):
    """Interface for checking a GitHub user's repository permission level."""

    async def has_write_or_admin(
        self,
        *,
        repo_full_name: str,
        username: str,
        installation_id: int | None,
    ) -> bool: ...


class GitHubCollaboratorPermissionChecker:
    """
    Checks ``GET /repos/{owner}/{repo}/collaborators/{username}/permission``
    against the GitHub REST API.
    """

    def __init__(
        self,
        *,
        api_base_url: str = "https://api.github.com",
        token: str | None = None,
    ) -> None:
        self._api_base_url = api_base_url.rstrip("/")
        self._token = token

    async def has_write_or_admin(
        self,
        *,
        repo_full_name: str,
        username: str,
        installation_id: int | None,
    ) -> bool:
        if not self._token or not repo_full_name or not username:
            return False

        url = (
            f"{self._api_base_url}/repos/{repo_full_name}"
            f"/collaborators/{username}/permission"
        )
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self._token}",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(url, headers=headers)
            if resp.status_code != 200:
                logger.info(
                    "GitHub permission check denied or failed",
                    repo=repo_full_name,
                    username=username,
                    status_code=resp.status_code,
                )
                return False
            perm = str(resp.json().get("permission") or "").lower()
            return perm in _ALLOWED_PERMISSIONS
        except Exception as exc:
            logger.warning(
                "GitHub permission check errored",
                repo=repo_full_name,
                username=username,
                error=str(exc),
            )
            return False


def is_pr_issue_comment(payload: dict[str, Any]) -> bool:
    """Return True if an ``issue_comment`` event belongs to a pull request."""
    if payload.get("action") != "created":
        return False
    issue = payload.get("issue") or {}
    return isinstance(issue.get("pull_request"), dict)
