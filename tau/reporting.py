"""Operational and success-criteria reporting.

Reports the numbers the pilot is judged on: share of delivered updates rated
relevant, duplicate and blocked counts, review effort, and cost per useful
notification.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from .feedback import POSITIVE_VERDICTS

# Entries in health() that represent something actually going wrong, as opposed
# to something merely worth knowing.
FAILURE_KEYS = (
    "failing_sources",
    "failed_notifications",
    "blocked_notifications",
)


def _scalar(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> Any:
    row = conn.execute(sql, params).fetchone()
    return row[0] if row else None


def stats(conn: sqlite3.Connection) -> dict[str, Any]:
    out: dict[str, Any] = {}

    out["runs"] = {
        row["status"]: row["n"]
        for row in conn.execute(
            "SELECT status, COUNT(*) AS n FROM runs GROUP BY status"
        )
    }
    out["source_checks"] = {
        row["status"]: row["n"]
        for row in conn.execute(
            "SELECT status, COUNT(*) AS n FROM source_checks GROUP BY status"
        )
    }
    out["items_ingested"] = _scalar(conn, "SELECT COUNT(*) FROM source_items") or 0
    out["candidate_pairs"] = _scalar(conn, "SELECT COUNT(*) FROM candidates") or 0
    out["matches"] = {
        row["status"]: row["n"]
        for row in conn.execute(
            "SELECT status, COUNT(*) AS n FROM matches GROUP BY status"
        )
    }
    out["notifications"] = {
        row["status"]: row["n"]
        for row in conn.execute(
            "SELECT status, COUNT(*) AS n FROM notifications GROUP BY status"
        )
    }

    # --- precision -------------------------------------------------------
    feedback_rows = list(
        conn.execute(
            "SELECT verdict, COUNT(*) AS n FROM feedback GROUP BY verdict"
        )
    )
    verdicts = {row["verdict"]: row["n"] for row in feedback_rows}
    total_feedback = sum(verdicts.values())
    positive = sum(n for v, n in verdicts.items() if v in POSITIVE_VERDICTS)
    out["feedback"] = verdicts
    out["feedback_total"] = total_feedback
    out["precision"] = (
        round(positive / total_feedback, 3) if total_feedback else None
    )
    sent = out["notifications"].get("sent", 0)
    out["engagement_rate"] = (
        round(total_feedback / sent, 3) if sent else None
    )

    # --- cost ------------------------------------------------------------
    cost = _scalar(conn, "SELECT COALESCE(SUM(cost_usd), 0) FROM llm_calls") or 0.0
    calls = _scalar(conn, "SELECT COUNT(*) FROM llm_calls") or 0
    cache_reads = (
        _scalar(conn, "SELECT COALESCE(SUM(cache_read_tokens), 0) FROM llm_calls") or 0
    )
    cache_writes = (
        _scalar(conn, "SELECT COALESCE(SUM(cache_write_tokens), 0) FROM llm_calls") or 0
    )
    uncached = (
        _scalar(conn, "SELECT COALESCE(SUM(input_tokens), 0) FROM llm_calls") or 0
    )
    out["llm"] = {
        "calls": calls,
        "total_cost_usd": round(cost, 4),
        "cost_per_call_usd": round(cost / calls, 5) if calls else None,
        "input_tokens_uncached": uncached,
        "cache_read_tokens": cache_reads,
        "cache_write_tokens": cache_writes,
        "cache_hit_share": (
            round(cache_reads / (cache_reads + cache_writes + uncached), 3)
            if (cache_reads + cache_writes + uncached)
            else None
        ),
        "errors": _scalar(
            conn, "SELECT COUNT(*) FROM llm_calls WHERE error IS NOT NULL"
        )
        or 0,
        "refusals": _scalar(
            conn, "SELECT COUNT(*) FROM llm_calls WHERE stop_reason = 'refusal'"
        )
        or 0,
    }
    out["cost_per_useful_notification_usd"] = (
        round(cost / positive, 4) if positive else None
    )

    # --- review effort ---------------------------------------------------
    reviews = _scalar(conn, "SELECT COUNT(*) FROM reviews") or 0
    edited = (
        _scalar(
            conn,
            "SELECT COUNT(*) FROM reviews WHERE edited_summary IS NOT NULL"
            " OR edited_action IS NOT NULL",
        )
        or 0
    )
    out["review"] = {
        "decisions": reviews,
        "edited": edited,
        "approval_rate": (
            round(
                (
                    _scalar(
                        conn, "SELECT COUNT(*) FROM reviews WHERE decision='approved'"
                    )
                    or 0
                )
                / reviews,
                3,
            )
            if reviews
            else None
        ),
        "pending": _scalar(
            conn, "SELECT COUNT(*) FROM matches WHERE status='pending_review'"
        )
        or 0,
    }

    # --- safety ----------------------------------------------------------
    out["authorisation_blocks"] = (
        _scalar(conn, "SELECT COUNT(*) FROM notifications WHERE status='blocked'") or 0
    )
    return out


def health(conn: sqlite3.Connection) -> dict[str, Any]:
    """What the owner of the system needs to look at.

    ``FAILURE_KEYS`` decides the exit code. A source that has never been checked
    is worth reporting but is the normal state right after ``tau init``, so it
    must not make the command fail.
    """
    failing_sources = [
        dict(row)
        for row in conn.execute(
            "SELECT source_id, error, started_at FROM source_checks"
            " WHERE status = 'error' AND id IN ("
            "   SELECT MAX(id) FROM source_checks GROUP BY source_id"
            " )"
        )
    ]
    failed_notifications = [
        dict(row)
        for row in conn.execute(
            "SELECT id, channel_id, attempts, last_error FROM notifications"
            " WHERE status = 'failed'"
        )
    ]
    stale = [
        dict(row)
        for row in conn.execute(
            "SELECT id, name, last_checked, poll_hours FROM sources"
            " WHERE enabled = 1 AND last_checked IS NULL"
        )
    ]
    return {
        "failing_sources": failing_sources,
        "failed_notifications": failed_notifications,
        "never_checked_sources": stale,
        "blocked_notifications": [
            dict(row)
            for row in conn.execute(
                "SELECT id, match_id, channel_id, last_error FROM notifications"
                " WHERE status = 'blocked'"
            )
        ],
    }
