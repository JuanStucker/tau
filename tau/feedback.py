"""Recipient feedback and threshold tuning.

Feedback is the only ground truth the system has about whether it is useful, so
it drives both the reported precision and the suggested relevance threshold.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from .db import audit, utcnow

VERDICTS = (
    "relevant",
    "not_relevant",
    "already_known",
    "wrong_project",
    "wrong_recipient",
)
# Which verdicts count as "this was worth sending" when computing precision.
POSITIVE_VERDICTS = {"relevant"}


def record(
    conn: sqlite3.Connection,
    notification_id: int,
    verdict: str,
    *,
    user_ref: str | None = None,
    note: str | None = None,
) -> None:
    if verdict not in VERDICTS:
        raise ValueError(f"verdict must be one of {list(VERDICTS)}, got {verdict!r}")
    row = conn.execute(
        "SELECT id, status FROM notifications WHERE id = ?", (notification_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"no notification with id {notification_id}")

    conn.execute(
        "INSERT INTO feedback (notification_id, user_ref, verdict, note, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (notification_id, user_ref, verdict, note, utcnow()),
    )
    audit(
        conn,
        actor=user_ref or "unknown",
        action="feedback.recorded",
        subject_type="notification",
        subject_id=notification_id,
        verdict=verdict,
    )
    conn.commit()


def labelled_matches(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Every notification that has feedback, with the score that produced it.

    Uses the most recent verdict per notification if a recipient changed their
    mind.
    """
    rows = conn.execute(
        """
        SELECT f.verdict, f.created_at, m.relevance, m.confidence, m.urgency,
               m.id AS match_id, n.id AS notification_id
        FROM feedback f
        JOIN notifications n ON n.id = f.notification_id
        JOIN matches m ON m.id = n.match_id
        ORDER BY f.notification_id, f.created_at
        """
    ).fetchall()
    latest: dict[int, dict[str, Any]] = {}
    for row in rows:
        latest[row["notification_id"]] = dict(row)
    return list(latest.values())


def suggest_threshold(
    conn: sqlite3.Connection, current: int
) -> dict[str, Any]:
    """Sweep candidate relevance thresholds against recorded feedback.

    Returns the threshold that keeps the most genuinely relevant updates while
    dropping the most unwanted ones (maximising F1 over the labelled set). With
    little feedback the honest answer is "not enough data", and that is what it
    says — a threshold moved on five data points is noise.
    """
    labelled = labelled_matches(conn)
    positives = [m for m in labelled if m["verdict"] in POSITIVE_VERDICTS]
    negatives = [m for m in labelled if m["verdict"] not in POSITIVE_VERDICTS]

    result: dict[str, Any] = {
        "labelled": len(labelled),
        "positive": len(positives),
        "negative": len(negatives),
        "current_threshold": current,
        "suggested_threshold": current,
        "confident": False,
        "note": "",
        "sweep": [],
    }
    if len(labelled) < 20 or not positives or not negatives:
        result["note"] = (
            f"only {len(labelled)} labelled notifications "
            f"({len(positives)} relevant, {len(negatives)} not) — too few to move "
            "the threshold on. Keep collecting feedback through the pilot."
        )
        return result

    best = (current, -1.0)
    for threshold in range(0, 101, 5):
        kept_pos = sum(1 for m in positives if m["relevance"] >= threshold)
        kept_neg = sum(1 for m in negatives if m["relevance"] >= threshold)
        precision = kept_pos / (kept_pos + kept_neg) if (kept_pos + kept_neg) else 0.0
        recall = kept_pos / len(positives)
        f1 = (
            2 * precision * recall / (precision + recall)
            if (precision + recall)
            else 0.0
        )
        result["sweep"].append(
            {
                "threshold": threshold,
                "precision": round(precision, 3),
                "recall": round(recall, 3),
                "f1": round(f1, 3),
            }
        )
        if f1 > best[1]:
            best = (threshold, f1)

    result["suggested_threshold"] = best[0]
    result["confident"] = True
    result["note"] = (
        f"best F1 {best[1]:.2f} at threshold {best[0]} over {len(labelled)} "
        "labelled notifications. Set TAU_RELEVANCE_THRESHOLD to apply it."
    )
    return result
