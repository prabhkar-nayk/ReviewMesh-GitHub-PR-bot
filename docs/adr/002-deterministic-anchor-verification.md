# ADR-002: Deterministic Anchor Verification Before Posting (D2)

- **Status**: Accepted
- **Date**: 2026-11-29

## Context
LLM agents frequently hallucinate file paths, line numbers, or diff hunk positions. Posting unverified inline comments causes GitHub 422 Unprocessable Entity errors or misleads developers on unrelated lines.

## Decision
The Orchestrator's Aggregator deterministically validates every `Finding` against the parsed unified diff (`file`, `line_start`, `line_end` within changed hunks). Unanchored or out-of-hunk findings are dropped (incrementing `reviewmesh_anchor_drops_total`), and only verified findings are posted as inline PR comments.

## Consequences
- **Positive**: Measured hallucinated-anchor rate dropped from **84.9% (73/86)** before verification to **0.0% (0)** after deterministic verification.
- **Negative**: Valid architectural comments about unchanged files cannot be posted inline and must instead appear in the PR summary comment.
- **Small-Team Merge Note**: Keep this as a pure Python module inside the Orchestrator—never split into a separate service.
