"""
Deterministic Aggregator for ReviewMesh (pure Python, no LLM).

Pipeline:
  1. Diff-anchor verification: parse the PR's unified diff with ``unidiff``,
     build the set of valid ``(file_path, new_line_number)`` pairs, and
     verify every finding's ``file`` and ``line_start..line_end``. Invalid
     anchors are demoted out of inline comments and counted via
     ``hallucinated_anchors_dropped``.
  2. Deduplication & ranking: merge overlapping findings on the same file and
     line window (keeping higher severity/confidence and combining evidence),
     and rank by ``score = severity_weight * confidence``.
  3. Budgeting: filter below ``min_severity``, keep the top
     ``max_inline_comments`` for inline PR comments, and move remaining
     findings to the summary section.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from shared.constants import DEFAULT_MAX_INLINE_COMMENTS, SEVERITY_ORDER
from shared.logging import get_logger
from shared.metrics import ANCHOR_DROPS_TOTAL
from shared.schemas import Finding, FindingState, Severity
from unidiff import PatchSet

logger = get_logger(__name__)

SEVERITY_WEIGHTS: dict[str, float] = {
    Severity.critical.value: 5.0,
    Severity.high.value: 4.0,
    Severity.medium.value: 3.0,
    Severity.low.value: 2.0,
    Severity.info.value: 1.0,
}


@dataclass(frozen=True)
class AggregationResult:
    """Structured output of the deterministic aggregator."""

    inline_findings: list[dict[str, Any]]
    summary_findings: list[dict[str, Any]]
    all_findings: list[dict[str, Any]]
    hallucinated_anchors_dropped: int
    filtered_below_min_severity: int


def _normalize_diff_path(raw_path: str) -> str:
    path = raw_path.replace("\\", "/")
    for prefix in ("a/", "b/"):
        if path.startswith(prefix):
            path = path[2:]
    return path.lstrip("./")


def build_valid_anchor_set(unified_diff: str) -> set[tuple[str, int]]:
    """
    Parse a unified diff with ``unidiff`` and return all valid
    ``(file_path, new_line_number)`` pairs present in the diff hunks.
    """
    if not unified_diff.strip():
        return set()

    patch = PatchSet.from_string(unified_diff)
    anchors: set[tuple[str, int]] = set()
    for patched_file in patch:
        if patched_file.is_removed_file:
            continue
        file_path = _normalize_diff_path(patched_file.path)
        for hunk in patched_file:
            for line in hunk:
                if not line.is_removed and line.target_line_no is not None:
                    anchors.add((file_path, int(line.target_line_no)))
    return anchors


def reconstruct_unified_diff(
    *,
    raw_diff: str | None = None,
    changed_files: list[dict[str, Any]] | None = None,
) -> str:
    """
    Return a unified diff string from ``raw_diff`` or ``changed_files`` entries.
    """
    if raw_diff and raw_diff.strip():
        return raw_diff

    parts: list[str] = []
    for item in changed_files or []:
        path = str(item.get("path") or "").lstrip("./")
        diff_text = str(item.get("diff") or "")
        if not path or not diff_text.strip():
            continue
        if "+++ " in diff_text and "--- " in diff_text:
            parts.append(diff_text.rstrip("\n"))
        else:
            parts.append(f"--- a/{path}\n+++ b/{path}\n{diff_text.rstrip()}")
    return "\n".join(parts) + ("\n" if parts else "")


def _is_anchor_valid(finding: Finding, valid_anchors: set[tuple[str, int]]) -> bool:
    norm_file = _normalize_diff_path(finding.file)
    return all(
        (norm_file, ln) in valid_anchors
        for ln in range(finding.line_start, finding.line_end + 1)
    )


def _merge_findings(base: Finding, incoming: Finding) -> Finding:
    """
    Merge two overlapping findings on the same file, keeping the higher
    severity and confidence and combining evidence.
    """
    base_sev = SEVERITY_ORDER.get(base.severity.value, 0)
    inc_sev = SEVERITY_ORDER.get(incoming.severity.value, 0)

    if (inc_sev, incoming.confidence) > (base_sev, base.confidence):
        primary, secondary = incoming, base
    else:
        primary, secondary = base, incoming

    combined_evidence = dict(primary.evidence)
    merged_sources = list(
        combined_evidence.get("merged_agents") or [primary.agent.value]
    )
    if secondary.agent.value not in merged_sources:
        merged_sources.append(secondary.agent.value)
    combined_evidence["merged_agents"] = merged_sources
    if secondary.evidence:
        combined_evidence["secondary_evidence"] = secondary.evidence

    return primary.model_copy(
        update={
            "line_start": min(base.line_start, incoming.line_start),
            "line_end": max(base.line_end, incoming.line_end),
            "evidence": combined_evidence,
            "suggested_fix": primary.suggested_fix or secondary.suggested_fix,
        }
    )


def deduplicate_findings(findings: list[Finding]) -> list[Finding]:
    """Merge findings that overlap on the same file and line window."""
    sorted_items = sorted(
        findings,
        key=lambda f: (_normalize_diff_path(f.file), f.line_start, f.line_end),
    )
    merged: list[Finding] = []
    for item in sorted_items:
        norm_item_file = _normalize_diff_path(item.file)
        placed = False
        for idx, existing in enumerate(merged):
            if _normalize_diff_path(existing.file) != norm_item_file:
                continue
            overlaps = (
                item.line_start <= existing.line_end
                and existing.line_start <= item.line_end
            )
            if overlaps:
                merged[idx] = _merge_findings(existing, item)
                placed = True
                break
        if not placed:
            merged.append(item)
    return merged


def score_finding(finding: Finding) -> float:
    """Compute ranking score = severity_weight * confidence."""
    weight = SEVERITY_WEIGHTS.get(finding.severity.value, 1.0)
    return round(weight * finding.confidence, 6)


def aggregate_findings(
    *,
    raw_findings: list[dict[str, Any]],
    unified_diff: str,
    min_severity: Severity | str = Severity.medium,
    max_inline_comments: int = DEFAULT_MAX_INLINE_COMMENTS,
) -> AggregationResult:
    """
    Deterministically verify anchors, deduplicate, rank, and budget findings.
    """
    min_sev_str = (
        min_severity.value if isinstance(min_severity, Severity) else str(min_severity)
    )
    min_sev_rank = SEVERITY_ORDER.get(
        min_sev_str, SEVERITY_ORDER[Severity.medium.value]
    )

    valid_anchors = build_valid_anchor_set(unified_diff)
    parsed: list[Finding] = []
    for item in raw_findings:
        try:
            parsed.append(Finding.model_validate(item))
        except Exception as exc:
            logger.warning(
                "Dropped malformed finding during aggregation", error=str(exc)
            )

    anchored: list[Finding] = []
    demoted: list[Finding] = []
    hallucinated_count = 0

    for finding in parsed:
        if _is_anchor_valid(finding, valid_anchors):
            anchored.append(finding)
        else:
            hallucinated_count += 1
            demoted.append(
                finding.model_copy(
                    update={
                        "state": FindingState.dropped,
                        "evidence": {
                            **finding.evidence,
                            "anchor_valid": False,
                        },
                    }
                )
            )

    if hallucinated_count:
        ANCHOR_DROPS_TOTAL.inc(hallucinated_count)
        logger.info(
            "Demoted findings with invalid diff anchors",
            hallucinated_anchors_dropped=hallucinated_count,
        )

    deduped_anchored = deduplicate_findings(anchored)
    deduped_demoted = deduplicate_findings(demoted)

    filtered_count = 0
    eligible_anchored: list[Finding] = []
    for finding in deduped_anchored:
        if SEVERITY_ORDER.get(finding.severity.value, 0) < min_sev_rank:
            filtered_count += 1
            continue
        eligible_anchored.append(finding)

    ranked_anchored = sorted(
        eligible_anchored,
        key=lambda f: (-score_finding(f), f.file, f.line_start),
    )

    inline_models = [
        f.model_copy(update={"state": FindingState.posted})
        for f in ranked_anchored[:max_inline_comments]
    ]
    overflow_models = [
        f.model_copy(update={"state": FindingState.dropped})
        for f in ranked_anchored[max_inline_comments:]
    ]
    summary_models = overflow_models + [
        f
        for f in deduped_demoted
        if SEVERITY_ORDER.get(f.severity.value, 0) >= min_sev_rank
    ]

    inline_dicts = [
        {**m.model_dump(mode="json"), "score": score_finding(m)} for m in inline_models
    ]
    summary_dicts = [
        {**m.model_dump(mode="json"), "score": score_finding(m)} for m in summary_models
    ]

    return AggregationResult(
        inline_findings=inline_dicts,
        summary_findings=summary_dicts,
        all_findings=inline_dicts + summary_dicts,
        hallucinated_anchors_dropped=hallucinated_count,
        filtered_below_min_severity=filtered_count,
    )
