"""
Shared async GitHub App & REST API client for ReviewMesh.

Used by:
- ``mcp-repo-reader`` to fetch read-only repository files at pinned refs.
- ``orchestrator`` (``fetch_context`` and ``post`` nodes) to fetch PR diffs
  and publish aggregated review comments + summary back to GitHub.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import jwt

GITHUB_API_BASE = "https://api.github.com"
_GITHUB_HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
}


@dataclass
class _CachedToken:
    token: str
    expires_at_epoch: float


class GitHubAppClient:
    """Async GitHub App client supporting JWT installation tokens and PAT fallback."""

    def __init__(
        self,
        *,
        app_id: str | None = None,
        private_key_pem: str | None = None,
        private_key_path: str | None = None,
        fallback_token: str | None = None,
        api_base: str = GITHUB_API_BASE,
        timeout_seconds: float = 15.0,
    ) -> None:
        self._app_id = (
            app_id if app_id is not None else os.getenv("GITHUB_APP_ID", "")
        ).strip()
        self._private_key_pem = (
            private_key_pem
            if private_key_pem is not None
            else os.getenv("GITHUB_PRIVATE_KEY", "")
        ).strip()
        self._private_key_path = (
            private_key_path
            if private_key_path is not None
            else os.getenv("GITHUB_PRIVATE_KEY_PATH", "")
        ).strip()
        self._fallback_token = (
            fallback_token
            if fallback_token is not None
            else (os.getenv("GITHUB_PERSONAL_TOKEN") or os.getenv("GITHUB_TOKEN") or "")
        ).strip()
        self._api_base = api_base.rstrip("/")
        self._timeout = timeout_seconds
        self._token_cache: dict[int, _CachedToken] = {}
        self._repo_installation_cache: dict[str, int] = {}

    def _load_private_key(self) -> str | None:
        if self._private_key_pem:
            return self._private_key_pem.replace("\\n", "\n")
        if self._private_key_path:
            p = Path(self._private_key_path)
            if p.is_file():
                return p.read_text(encoding="utf-8")
        return None

    @property
    def is_configured(self) -> bool:
        """Return True if either GitHub App credentials or a fallback PAT are available."""
        has_app = bool(self._app_id and self._load_private_key())
        return has_app or bool(self._fallback_token)

    def _build_app_jwt(self) -> str:
        pem = self._load_private_key()
        if not self._app_id or not pem:
            raise RuntimeError("GITHUB_APP_ID and private key are required for JWT")
        now = int(time.time())
        payload = {
            "iat": now - 60,
            "exp": now + 540,
            "iss": self._app_id,
        }
        return jwt.encode(payload, pem, algorithm="RS256")

    async def _resolve_installation_id(
        self, client: httpx.AsyncClient, repo: str
    ) -> int:
        cached = self._repo_installation_cache.get(repo)
        if cached is not None:
            return cached
        app_jwt = self._build_app_jwt()
        resp = await client.get(
            f"{self._api_base}/repos/{repo}/installation",
            headers={**_GITHUB_HEADERS, "Authorization": f"Bearer {app_jwt}"},
        )
        resp.raise_for_status()
        inst_id = int(resp.json()["id"])
        self._repo_installation_cache[repo] = inst_id
        return inst_id

    async def get_access_token(
        self,
        *,
        repo: str | None = None,
        installation_id: int | None = None,
    ) -> str | None:
        """Obtain a GitHub App installation token (cached) or fallback PAT."""
        pem = self._load_private_key()
        if not (self._app_id and pem):
            return self._fallback_token or None

        async with httpx.AsyncClient(timeout=self._timeout) as client:
            inst_id = installation_id
            if inst_id is None:
                if not repo:
                    return self._fallback_token or None
                inst_id = await self._resolve_installation_id(client, repo)

            cached = self._token_cache.get(inst_id)
            if cached and cached.expires_at_epoch > time.time() + 60:
                return cached.token

            app_jwt = self._build_app_jwt()
            resp = await client.post(
                f"{self._api_base}/app/installations/{inst_id}/access_tokens",
                headers={**_GITHUB_HEADERS, "Authorization": f"Bearer {app_jwt}"},
            )
            resp.raise_for_status()
            data = resp.json()
            token = str(data["token"])
            expires_at_raw = str(data.get("expires_at") or "")
            expires_epoch = time.time() + 3000
            if expires_at_raw:
                try:
                    expires_epoch = datetime.fromisoformat(expires_at_raw).timestamp()
                except ValueError:
                    pass
            self._token_cache[inst_id] = _CachedToken(
                token=token, expires_at_epoch=expires_epoch
            )
            return token

    async def get_pull_request_files(
        self,
        *,
        repo: str,
        pr_number: int,
        installation_id: int | None = None,
        max_pages: int = 5,
    ) -> list[dict[str, Any]]:
        """Fetch changed files and patches for a PR from GitHub REST API."""
        token = await self.get_access_token(repo=repo, installation_id=installation_id)
        if not token:
            return []

        headers = {**_GITHUB_HEADERS, "Authorization": f"Bearer {token}"}
        files: list[dict[str, Any]] = []
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            for page in range(1, max_pages + 1):
                resp = await client.get(
                    f"{self._api_base}/repos/{repo}/pulls/{pr_number}/files",
                    params={"per_page": 100, "page": page},
                    headers=headers,
                )
                resp.raise_for_status()
                batch = resp.json()
                if not isinstance(batch, list) or not batch:
                    break
                for item in batch:
                    if item.get("status") == "removed":
                        continue
                    files.append(
                        {
                            "path": str(item.get("filename") or ""),
                            "diff": str(item.get("patch") or ""),
                            "status": str(item.get("status") or "modified"),
                            "additions": int(item.get("additions") or 0),
                            "deletions": int(item.get("deletions") or 0),
                        }
                    )
                if len(batch) < 100:
                    break
        return files

    async def get_file_content(
        self,
        *,
        repo: str,
        ref: str,
        path: str,
        installation_id: int | None = None,
    ) -> str | None:
        """Fetch raw file content from GitHub at a pinned ref; return None on 404."""
        token = await self.get_access_token(repo=repo, installation_id=installation_id)
        if not token:
            return None

        clean_path = path.lstrip("/")
        headers = {
            "Accept": "application/vnd.github.raw+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Authorization": f"Bearer {token}",
        }
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.get(
                f"{self._api_base}/repos/{repo}/contents/{clean_path}",
                params={"ref": ref},
                headers=headers,
            )
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.text

    async def create_pull_request_review(
        self,
        *,
        repo: str,
        pr_number: int,
        commit_id: str | None,
        body: str,
        comments: list[dict[str, Any]],
        installation_id: int | None = None,
    ) -> dict[str, Any]:
        """
        Publish a PR review with inline comments and summary body.

        If GitHub rejects inline anchors with 422, falls back to posting a
        summary-only review so findings are never silently dropped.
        """
        token = await self.get_access_token(repo=repo, installation_id=installation_id)
        if not token:
            return {
                "posted": False,
                "reason": "no_github_credentials",
                "comment_ids": [],
            }

        headers = {**_GITHUB_HEADERS, "Authorization": f"Bearer {token}"}
        payload: dict[str, Any] = {
            "event": "COMMENT",
            "body": body,
        }
        if commit_id and len(commit_id) == 40:
            payload["commit_id"] = commit_id
        if comments:
            payload["comments"] = comments

        url = f"{self._api_base}/repos/{repo}/pulls/{pr_number}/reviews"
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.post(url, json=payload, headers=headers)
            if resp.status_code == 422 and comments:
                # Anchor mismatch on GitHub side: fall back to summary-only review
                fallback_lines = [
                    body,
                    "",
                    "### Inline Comments (Summary Fallback)",
                ]
                for c in comments:
                    fallback_lines.append(
                        f"- **`{c.get('path')}:{c.get('line')}`** — {c.get('body')}"
                    )
                fallback_payload = {
                    "event": "COMMENT",
                    "body": "\n".join(fallback_lines),
                }
                if commit_id and len(commit_id) == 40:
                    fallback_payload["commit_id"] = commit_id
                resp = await client.post(url, json=fallback_payload, headers=headers)

            resp.raise_for_status()
            review_data = resp.json()
            review_id = review_data.get("id")
            comment_ids = [int(review_id)] if isinstance(review_id, int) else []

            # Fetch individual review comment IDs created as part of the review
            if isinstance(review_id, int) and comments:
                c_resp = await client.get(
                    f"{url}/{review_id}/comments",
                    headers=headers,
                )
                if c_resp.status_code == 200 and isinstance(c_resp.json(), list):
                    comment_ids = [
                        int(item["id"])
                        for item in c_resp.json()
                        if isinstance(item, dict) and isinstance(item.get("id"), int)
                    ] or comment_ids

            return {
                "posted": True,
                "review_id": review_id,
                "comment_ids": comment_ids,
            }
