"""Unit tests for the Deterministic Aggregator (diff anchoring, dedup, ranking, budgeting)."""

from __future__ import annotations

from orchestrator.aggregator import (
    aggregate_findings,
    build_valid_anchor_set,
    reconstruct_unified_diff,
)
from shared.schemas import AgentType, Finding, FindingState, Severity

SAMPLE_DIFF = """\
--- a/src/auth.py
+++ b/src/auth.py
@@ -10,2 +10,4 @@
 def verify(token):
-    return token == "secret"
+    if not token:
+        return False
+    return hmac.compare_digest(token, "secret")
"""


def _finding(
    *,
    agent: AgentType = AgentType.logic,
    file: str = "src/auth.py",
    line_start: int = 11,
    line_end: int = 12,
    severity: Severity = Severity.high,
    confidence: float = 0.8,
    evidence: dict | None = None,
) -> dict:
    return Finding(
        agent=agent,
        file=file,
        line_start=line_start,
        line_end=line_end,
        severity=severity,
        category="test-cat",
        confidence=confidence,
        title="Test finding",
        explanation="Detailed explanation.",
        evidence=evidence or {"source": agent.value},
    ).model_dump(mode="json")


def test_build_valid_anchor_set_excludes_removed_and_out_of_hunk_lines() -> None:
    anchors = build_valid_anchor_set(SAMPLE_DIFF)
    # Line 10 (context), 11, 12, 13 (added), 14? Wait: hunk has 5 new lines: 10..14
    assert ("src/auth.py", 10) in anchors
    assert ("src/auth.py", 11) in anchors
    assert ("src/auth.py", 12) in anchors
    assert ("src/auth.py", 13) in anchors
    # Line 99 is outside diff hunk
    assert ("src/auth.py", 99) not in anchors


def test_hallucinated_anchors_are_demoted_and_counted() -> None:
    result = aggregate_findings(
        raw_findings=[
            _finding(file="src/auth.py", line_start=11, line_end=12),  # valid
            _finding(file="src/auth.py", line_start=99, line_end=101),  # bad line
            _finding(file="src/nonexistent.py", line_start=1, line_end=2),  # bad file
        ],
        unified_diff=SAMPLE_DIFF,
    )
    assert len(result.inline_findings) == 1
    assert result.hallucinated_anchors_dropped == 2
    assert len(result.summary_findings) == 2
    assert all(
        f["state"] == FindingState.dropped.value
        and f["evidence"]["anchor_valid"] is False
        for f in result.summary_findings
    )


def test_deduplicates_overlapping_findings_and_combines_evidence() -> None:
    result = aggregate_findings(
        raw_findings=[
            _finding(
                agent=AgentType.logic,
                line_start=11,
                line_end=12,
                severity=Severity.medium,
                confidence=0.7,
                evidence={"from": "logic"},
            ),
            _finding(
                agent=AgentType.security,
                line_start=12,
                line_end=13,
                severity=Severity.critical,
                confidence=0.9,
                evidence={"from": "security"},
            ),
        ],
        unified_diff=SAMPLE_DIFF,
    )
    assert len(result.inline_findings) == 1
    merged = result.inline_findings[0]
    assert merged["severity"] == Severity.critical.value
    assert merged["confidence"] == 0.9
    assert merged["line_start"] == 11
    assert merged["line_end"] == 13
    assert set(merged["evidence"]["merged_agents"]) == {"security", "logic"}
    assert merged["score"] == 5.0 * 0.9


def test_budgeting_filters_min_severity_and_caps_inline_comments() -> None:
    diff = reconstruct_unified_diff(
        changed_files=[
            {
                "path": "src/big.py",
                "diff": "@@ -0,0 +1,5 @@\n+a=1\n+b=2\n+c=3\n+d=4\n+e=5\n",
            }
        ]
    )
    raw = [
        _finding(
            file="src/big.py",
            line_start=1,
            line_end=1,
            severity=Severity.low,
            confidence=0.9,
        ),
        _finding(
            file="src/big.py",
            line_start=2,
            line_end=2,
            severity=Severity.medium,
            confidence=0.6,
        ),
        _finding(
            file="src/big.py",
            line_start=3,
            line_end=3,
            severity=Severity.high,
            confidence=0.8,
        ),
        _finding(
            file="src/big.py",
            line_start=4,
            line_end=4,
            severity=Severity.critical,
            confidence=0.9,
        ),
    ]
    result = aggregate_findings(
        raw_findings=raw,
        unified_diff=diff,
        min_severity=Severity.medium,
        max_inline_comments=2,
    )
    assert result.filtered_below_min_severity == 1  # low filtered out
    assert len(result.inline_findings) == 2
    assert [f["severity"] for f in result.inline_findings] == ["critical", "high"]
    assert len(result.summary_findings) == 1
    assert result.summary_findings[0]["severity"] == "medium"
