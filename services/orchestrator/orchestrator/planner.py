"""
Rules-first planner and diff chunker for the ReviewMesh Orchestrator.

Responsibilities:
  1. Fetch ``.reviewmesh.yml`` via ``mcp-repo-reader`` and validate against
     ``RepoConfig``. On invalid YAML or schema errors, fall back to defaults and
     record a warning in ``run_notices``.
  2. Filter out ignored paths (``dist/**``, ``vendor/**``, ``**/*.lock``,
     generated files, plus repo-configured ``ignore`` globs).
  3. Short-circuit docs/markdown-only PRs by skipping code agents and flagging
     ``skip_review=True`` for a brief summary comment.
  4. Deterministically detect risk areas (``auth``, ``sql``, ``dependencies``,
     ``ci_yaml``), prioritize risky files first, and cap total files and
     changed lines.
  5. Chunk unified diffs by file/hunk to fit token budgets and assign each
     selected agent its step, token, and dollar budget.
  6. Only invoke a small routing LLM if the deterministic rule table hits an
     ambiguous case.
"""

from __future__ import annotations

import fnmatch
import math
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Protocol

import httpx
import yaml
from pydantic import ValidationError
from shared.logging import get_logger
from shared.schemas import AgentType, RepoConfig

from .config import OrchestratorSettings

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Default ignore patterns & docs-only detection
# ---------------------------------------------------------------------------

DEFAULT_IGNORE_GLOBS: tuple[str, ...] = (
    "dist/**",
    "build/**",
    "vendor/**",
    "node_modules/**",
    "**/*.lock",
    "package-lock.json",
    "uv.lock",
    "poetry.lock",
    "Cargo.lock",
    "**/*.min.js",
    "**/*.min.css",
    "**/*.pb.go",
    "**/*_pb2.py",
    "**/*.generated.*",
    "**/__generated__/**",
)

DOCS_EXTENSIONS: frozenset[str] = frozenset({".md", ".mdx", ".rst", ".txt"})
DOCS_FILENAMES: frozenset[str] = frozenset(
    {"README", "README.md", "CHANGELOG", "CHANGELOG.md", "LICENSE", "LICENSE.md"}
)
KNOWN_CODE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".py",
        ".js",
        ".jsx",
        ".ts",
        ".tsx",
        ".go",
        ".rs",
        ".java",
        ".kt",
        ".rb",
        ".php",
        ".cs",
        ".cpp",
        ".c",
        ".h",
        ".hpp",
        ".sql",
        ".sh",
        ".bash",
    }
)

# ---------------------------------------------------------------------------
# Deterministic risk-area rules
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RiskRule:
    """Rule matching file paths and/or diff contents to a risk area."""

    tag: str
    weight: int
    path_pattern: re.Pattern[str] | None = None
    diff_pattern: re.Pattern[str] | None = None


RISK_RULES: tuple[RiskRule, ...] = (
    RiskRule(
        tag="auth",
        weight=100,
        path_pattern=re.compile(
            r"(?:^|/)(?:auth|login|oauth|jwt|session|rbac|permission|acl|security|crypto|secrets?)(?:[./_-]|$)",
            re.IGNORECASE,
        ),
        diff_pattern=re.compile(
            r"(?:jwt\.|bcrypt|argon2|hmac\.compare_digest|oauth|password|verify_signature|access_token|secret_key)",
            re.IGNORECASE,
        ),
    ),
    RiskRule(
        tag="sql",
        weight=90,
        path_pattern=re.compile(
            r"(?:\.sql$|migrations?/|alembic/|models\.py$|schema\.py$|queries)",
            re.IGNORECASE,
        ),
        diff_pattern=re.compile(
            r"(?:\b(?:SELECT|INSERT|UPDATE|DELETE|DROP|ALTER)\b|\.(?:execute|raw)\(|text\(|cursor\.)",
            re.IGNORECASE,
        ),
    ),
    RiskRule(
        tag="ci_yaml",
        weight=75,
        path_pattern=re.compile(
            r"(?:^\.github/workflows/.*\.ya?ml$|^\.gitlab-ci\.yml$|^\.circleci/|Jenkinsfile$)",
            re.IGNORECASE,
        ),
    ),
    RiskRule(
        tag="dependencies",
        weight=70,
        path_pattern=re.compile(
            r"(?:^|/)(?:pyproject\.toml|requirements.*\.txt|package\.json|go\.mod|Cargo\.toml|Gemfile|pom\.xml|Dockerfile)$",
            re.IGNORECASE,
        ),
    ),
)

_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@", re.MULTILINE)


# ---------------------------------------------------------------------------
# Client Protocols
# ---------------------------------------------------------------------------


class RepoReaderClient(Protocol):
    """Minimal interface for reading repository files via mcp-repo-reader."""

    async def read_file(self, *, repo: str, ref: str, path: str) -> str | None: ...


class RoutingLLMClient(Protocol):
    """Optional small LLM router used only when deterministic rules are ambiguous."""

    async def select_agents(
        self, *, file_paths: list[str], available_agents: list[str]
    ) -> list[str]: ...


class HttpRepoReaderClient:
    """HTTP client for ``mcp-repo-reader``."""

    def __init__(
        self,
        base_url: str,
        *,
        installation_id: int | None = None,
        timeout_seconds: float = 5.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._installation_id = installation_id
        self._timeout = timeout_seconds

    async def read_file(self, *, repo: str, ref: str, path: str) -> str | None:
        url = f"{self._base_url}/tools/read_file"
        payload: dict[str, Any] = {"repo": repo, "ref": ref, "path": path}
        if self._installation_id is not None:
            payload["installation_id"] = self._installation_id
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.post(url, json=payload)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        data = resp.json()
        content = data.get("content")
        return content if isinstance(content, str) else None


# ---------------------------------------------------------------------------
# Config Loading & Validation
# ---------------------------------------------------------------------------


async def load_repo_config(
    *,
    repo: str,
    head_sha: str,
    repo_reader: RepoReaderClient | None,
    run_notices: list[str],
) -> RepoConfig:
    """
    Fetch ``.reviewmesh.yml`` via ``mcp-repo-reader`` and validate ``RepoConfig``.

    On missing file, returns defaults silently. On invalid YAML or schema
    validation failure, falls back to defaults and appends a warning to
    ``run_notices``.
    """
    if repo_reader is None:
        return RepoConfig()

    try:
        raw_yaml = await repo_reader.read_file(
            repo=repo, ref=head_sha, path=".reviewmesh.yml"
        )
    except Exception as exc:
        warning = f"Failed to fetch .reviewmesh.yml ({exc}); using default config."
        logger.warning("Failed fetching .reviewmesh.yml", repo=repo, error=str(exc))
        run_notices.append(warning)
        return RepoConfig()

    if raw_yaml is None or not raw_yaml.strip():
        return RepoConfig()

    try:
        parsed = yaml.safe_load(raw_yaml)
    except yaml.YAMLError as exc:
        warning = f"Invalid .reviewmesh.yml YAML syntax ({exc}); using default config."
        logger.warning("Invalid .reviewmesh.yml YAML", repo=repo, error=str(exc))
        run_notices.append(warning)
        return RepoConfig()

    if parsed is None:
        return RepoConfig()
    if not isinstance(parsed, dict):
        warning = (
            "Invalid .reviewmesh.yml (expected mapping at root); using default config."
        )
        run_notices.append(warning)
        return RepoConfig()

    try:
        return RepoConfig.model_validate(parsed)
    except ValidationError as exc:
        warning = f"Invalid .reviewmesh.yml schema ({exc.error_count()} errors); using default config."
        logger.warning("Invalid .reviewmesh.yml schema", repo=repo, error=str(exc))
        run_notices.append(warning)
        return RepoConfig()


# ---------------------------------------------------------------------------
# Path Filtering, Risk Detection, & Diff Chunking
# ---------------------------------------------------------------------------


def matches_glob(path: str, pattern: str) -> bool:
    """Match a POSIX repo-relative path against a glob pattern supporting ``**``."""
    norm_path = path.lstrip("./")
    norm_pattern = pattern.lstrip("./")
    if fnmatch.fnmatch(norm_path, norm_pattern):
        return True
    if "**/" in norm_pattern:
        # Also match root-level files when pattern starts with **/
        stripped = norm_pattern.replace("**/", "", 1)
        if fnmatch.fnmatch(norm_path, stripped):
            return True
    if norm_pattern.endswith("/**"):
        prefix = norm_pattern[:-3].rstrip("/")
        if norm_path == prefix or norm_path.startswith(f"{prefix}/"):
            return True
    return PurePosixPath(norm_path).match(norm_pattern)


def is_ignored_path(path: str, extra_globs: list[str] | None = None) -> bool:
    """Return True if ``path`` matches built-in or repo-configured ignore globs."""
    patterns = list(DEFAULT_IGNORE_GLOBS) + list(extra_globs or [])
    return any(matches_glob(path, pattern) for pattern in patterns)


def is_docs_file(path: str) -> bool:
    """Return True if ``path`` is documentation or markdown."""
    p = PurePosixPath(path.lstrip("./"))
    if p.name in DOCS_FILENAMES or p.suffix.lower() in DOCS_EXTENSIONS:
        return True
    return len(p.parts) > 0 and p.parts[0].lower() == "docs"


def detect_risk_areas(path: str, diff_text: str) -> tuple[list[str], int]:
    """Deterministically detect risk tags and compute a priority score."""
    tags: list[str] = []
    score = 0
    for rule in RISK_RULES:
        matched = False
        if rule.path_pattern and rule.path_pattern.search(path):
            matched = True
        if not matched and rule.diff_pattern and rule.diff_pattern.search(diff_text):
            matched = True
        if matched:
            tags.append(rule.tag)
            score += rule.weight
    return tags, score


def estimate_tokens(text: str) -> int:
    """Fast deterministic token estimate (~4 characters per token)."""
    if not text:
        return 0
    return max(1, math.ceil(len(text) / 4))


def count_changed_lines(diff_text: str) -> int:
    """Count added/removed lines in a unified diff (excluding +++ / --- headers)."""
    count = 0
    for line in diff_text.splitlines():
        if line.startswith(("+++", "---", "@@")):
            continue
        if line.startswith(("+", "-")):
            count += 1
    return count


def split_diff_into_hunks(diff_text: str) -> list[str]:
    """Split a single file's unified diff into hunk strings."""
    if not diff_text.strip():
        return []
    matches = list(_HUNK_HEADER_RE.finditer(diff_text))
    if not matches:
        return [diff_text]
    hunks: list[str] = []
    for idx, match in enumerate(matches):
        start = match.start()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(diff_text)
        hunk = diff_text[start:end].strip()
        if hunk:
            hunks.append(hunk)
    return hunks


def chunk_file_diff(
    *,
    path: str,
    diff_text: str,
    risk_tags: list[str],
    max_chunk_tokens: int,
) -> list[dict[str, Any]]:
    """
    Chunk a file's diff by hunk so each chunk fits within ``max_chunk_tokens``.
    """
    hunks = split_diff_into_hunks(diff_text)
    if not hunks:
        return []

    chunks: list[dict[str, Any]] = []
    current_hunks: list[str] = []
    current_tokens = 0

    for hunk in hunks:
        hunk_tokens = estimate_tokens(hunk)
        if current_hunks and (current_tokens + hunk_tokens > max_chunk_tokens):
            chunks.append(
                {
                    "file": path,
                    "risk_tags": risk_tags,
                    "diff": "\n".join(current_hunks),
                    "estimated_tokens": current_tokens,
                }
            )
            current_hunks = [hunk]
            current_tokens = hunk_tokens
        else:
            current_hunks.append(hunk)
            current_tokens += hunk_tokens

    if current_hunks:
        chunks.append(
            {
                "file": path,
                "risk_tags": risk_tags,
                "diff": "\n".join(current_hunks),
                "estimated_tokens": current_tokens,
            }
        )
    return chunks


# ---------------------------------------------------------------------------
# Planner Entrypoint
# ---------------------------------------------------------------------------


def _enabled_agents_from_config(repo_config: RepoConfig) -> list[str]:
    enabled: list[str] = []
    if repo_config.agents.logic:
        enabled.append(AgentType.logic.value)
    if repo_config.agents.security:
        enabled.append(AgentType.security.value)
    if repo_config.agents.tests:
        enabled.append(AgentType.tests.value)
    return enabled


def _is_ambiguous_routing(files: list[dict[str, Any]]) -> bool:
    """
    Return True only when no file has a known code extension and no risk tags
    were triggered (e.g., unfamiliar config/template extensions).
    """
    has_known_code = any(
        PurePosixPath(f["path"]).suffix.lower() in KNOWN_CODE_EXTENSIONS for f in files
    )
    has_risk_tags = any(bool(f["risk_tags"]) for f in files)
    return not has_known_code and not has_risk_tags


def _allocate_agent_budgets(
    *,
    selected_agents: list[str],
    all_risk_tags: set[str],
    settings: OrchestratorSettings,
) -> dict[str, dict[str, Any]]:
    """Distribute step, token, and dollar budgets across selected agents."""
    if not selected_agents:
        return {}

    weights: dict[str, float] = {}
    for agent in selected_agents:
        if agent == AgentType.security.value and (
            all_risk_tags & {"auth", "sql", "ci_yaml", "dependencies"}
        ):
            weights[agent] = 1.5
        else:
            weights[agent] = 1.0

    total_weight = sum(weights.values())
    budgets: dict[str, dict[str, Any]] = {}
    for agent in selected_agents:
        share = weights[agent] / total_weight
        budgets[agent] = {
            "step_budget": settings.planner_step_budget_per_agent,
            "token_budget": max(
                1_000, int(settings.planner_total_token_budget * share)
            ),
            "dollar_budget": round(settings.planner_total_dollar_budget * share, 4),
        }
    return budgets


async def build_review_plan(
    *,
    repo: str,
    head_sha: str,
    changed_files: list[dict[str, Any]],
    settings: OrchestratorSettings,
    repo_reader: RepoReaderClient | None = None,
    routing_llm: RoutingLLMClient | None = None,
) -> dict[str, Any]:
    """
    Build a deterministic, budget-bounded review plan from PR changed files.

    Each entry in ``changed_files`` is expected to have:
      ``{"path": str, "diff": str}`` (with optional ``changed_lines``).
    """
    run_notices: list[str] = []
    repo_config = await load_repo_config(
        repo=repo,
        head_sha=head_sha,
        repo_reader=repo_reader,
        run_notices=run_notices,
    )

    ignored_files: list[str] = []
    candidates: list[dict[str, Any]] = []

    for item in changed_files:
        path = str(item.get("path") or "")
        diff_text = str(item.get("diff") or "")
        if not path:
            continue
        if is_ignored_path(path, repo_config.ignore):
            ignored_files.append(path)
            continue
        risk_tags, risk_score = detect_risk_areas(path, diff_text)
        raw_changed_lines = item.get("changed_lines")
        changed_lines = (
            int(raw_changed_lines)
            if raw_changed_lines is not None
            else count_changed_lines(diff_text)
        )
        candidates.append(
            {
                "path": path,
                "diff": diff_text,
                "risk_tags": risk_tags,
                "risk_score": risk_score,
                "changed_lines": changed_lines,
            }
        )

    # Short-circuit if no reviewable files remain or only docs/markdown changed.
    if not candidates or all(is_docs_file(c["path"]) for c in candidates):
        skip_reason = "no_reviewable_files" if not candidates else "docs_only"
        return {
            "skip_review": True,
            "skip_reason": skip_reason,
            "summary_message": (
                "ReviewMesh skipped code-review agents because only documentation "
                "or ignored files changed in this pull request."
            ),
            "agents": [],
            "agent_budgets": {},
            "code_chunks": [],
            "risk_areas": [],
            "ignored_files": ignored_files,
            "repo_config": repo_config.model_dump(mode="json"),
            "run_notices": run_notices,
        }

    # Prioritize risky files first, then smaller diffs, then deterministic path.
    candidates.sort(key=lambda c: (-c["risk_score"], c["changed_lines"], c["path"]))

    selected_files: list[dict[str, Any]] = []
    total_lines = 0
    dropped_files: list[str] = []

    for cand in candidates:
        if len(selected_files) >= settings.planner_max_files:
            dropped_files.append(cand["path"])
            continue
        if (
            selected_files
            and total_lines + cand["changed_lines"] > settings.planner_max_changed_lines
        ):
            dropped_files.append(cand["path"])
            continue
        selected_files.append(cand)
        total_lines += cand["changed_lines"]

    if dropped_files:
        run_notices.append(
            f"Capped review scope to {len(selected_files)} files / {total_lines} "
            f"changed lines ({len(dropped_files)} lower-priority file(s) omitted)."
        )

    code_chunks: list[dict[str, Any]] = []
    all_risk_tags: set[str] = set()
    for f in selected_files:
        all_risk_tags.update(f["risk_tags"])
        code_chunks.extend(
            chunk_file_diff(
                path=f["path"],
                diff_text=f["diff"],
                risk_tags=f["risk_tags"],
                max_chunk_tokens=settings.planner_max_chunk_tokens,
            )
        )

    enabled_agents = _enabled_agents_from_config(repo_config)
    selected_agents = list(enabled_agents)

    # Only call a small routing LLM when deterministic rules hit an ambiguous case.
    if (
        enabled_agents
        and _is_ambiguous_routing(selected_files)
        and routing_llm is not None
    ):
        try:
            routed = await routing_llm.select_agents(
                file_paths=[f["path"] for f in selected_files],
                available_agents=enabled_agents,
            )
            valid = [a for a in routed if a in enabled_agents]
            if valid:
                selected_agents = valid
        except Exception as exc:
            logger.warning(
                "Routing LLM fallback failed; using enabled agents", error=str(exc)
            )

    agent_budgets = _allocate_agent_budgets(
        selected_agents=selected_agents,
        all_risk_tags=all_risk_tags,
        settings=settings,
    )

    return {
        "skip_review": False,
        "skip_reason": None,
        "agents": selected_agents,
        "agent_budgets": agent_budgets,
        "code_chunks": code_chunks,
        "risk_areas": sorted(all_risk_tags),
        "selected_files": [f["path"] for f in selected_files],
        "ignored_files": ignored_files,
        "dropped_files": dropped_files,
        "repo_config": repo_config.model_dump(mode="json"),
        "run_notices": run_notices,
    }
