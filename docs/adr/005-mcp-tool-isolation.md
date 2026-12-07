# ADR-005: Dedicated MCP Servers for Tool Isolation (D5)

- **Status**: Accepted
- **Date**: 2026-11-29

## Context
Giving LLM agents direct filesystem, git, or GitHub API credentials increases the blast radius of prompt-injection attacks where untrusted PR content tries to exfiltrate environment variables or invoke unauthorized tools.

## Decision
Agents have zero direct access to GitHub tokens, databases, or host filesystems. Context retrieval and static checks are mediated by two dedicated MCP servers: `mcp-repo-reader` (read-only file/diff/blame slices) and `mcp-analysis` (sandboxed static analyzers).

## Consequences
- **Positive**: Combined with prompt-injection sanitization, adversarial injection success rate dropped from **83.3%** (baseline) to **0.0%** (12/12 adversarial PRs flagged, 0 unauthorized tool calls or secret leaks).
- **Negative**: Extra network hop per tool call and schema maintenance across MCP boundaries.
- **Small-Team Merge Note**: For a small team, `mcp-repo-reader` can be folded into an in-process read-only service client inside the Orchestrator, keeping only `mcp-analysis` isolated if running external analyzer binaries.
