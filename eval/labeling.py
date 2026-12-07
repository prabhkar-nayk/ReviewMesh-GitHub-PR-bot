"""
Comment precision and inter-annotator agreement (Cohen's kappa) utilities.
"""

from __future__ import annotations

from collections.abc import Sequence

VALID_LABELS = ("useful", "not_useful", "wrong")


def compute_comment_precision(labels: Sequence[str]) -> dict[str, float | int]:
    """
    Compute precision and label breakdown for posted comments.

    ``precision = count(useful) / total_labeled``.
    """
    total = len(labels)
    if total == 0:
        return {
            "total": 0,
            "useful": 0,
            "not_useful": 0,
            "wrong": 0,
            "precision": 0.0,
        }

    useful = sum(1 for lbl in labels if lbl == "useful")
    not_useful = sum(1 for lbl in labels if lbl == "not_useful")
    wrong = sum(1 for lbl in labels if lbl == "wrong")
    return {
        "total": total,
        "useful": useful,
        "not_useful": not_useful,
        "wrong": wrong,
        "precision": round(useful / total, 4),
    }


def compute_cohens_kappa(
    annotator_a: Sequence[str],
    annotator_b: Sequence[str],
) -> dict[str, float]:
    """
    Compute percent agreement and Cohen's kappa between two annotators.
    """
    if len(annotator_a) != len(annotator_b):
        raise ValueError("Annotator label lists must have identical length")
    n = len(annotator_a)
    if n == 0:
        return {"percent_agreement": 0.0, "cohens_kappa": 0.0}

    agree = sum(1 for a, b in zip(annotator_a, annotator_b, strict=True) if a == b)
    po = agree / n

    pe = 0.0
    for label in VALID_LABELS:
        pa = sum(1 for a in annotator_a if a == label) / n
        pb = sum(1 for b in annotator_b if b == label) / n
        pe += pa * pb

    kappa = 1.0 if pe >= 1.0 else (po - pe) / (1.0 - pe)
    return {
        "percent_agreement": round(po, 4),
        "cohens_kappa": round(kappa, 4),
    }
