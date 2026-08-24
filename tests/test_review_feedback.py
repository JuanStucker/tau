from __future__ import annotations

import pytest

from tau import feedback as feedback_mod
from tau.delivery import publish
from tau.pipeline import run_pipeline
from tau.registry import active_projects, topics_by_id
from tau.reporting import health, stats
from tau.review import build_review_deck, decide, pending
from tau.stub import StubClassifier


def _run(conn, settings):
    settings.relevance_threshold = 0
    run_pipeline(
        conn,
        settings,
        StubClassifier(active_projects(conn), topics_by_id(conn)),
        force=True,
    )


def test_review_decision_is_recorded(conn, settings):
    _run(conn, settings)
    match_id = pending(conn)[0]["id"]
    decide(conn, match_id, "rejected", reviewer="tester", note="already circulated")

    row = conn.execute(
        "SELECT decision, reviewer, note FROM reviews WHERE match_id = ?", (match_id,)
    ).fetchone()
    assert row["decision"] == "rejected"
    assert row["reviewer"] == "tester"
    status = conn.execute(
        "SELECT status FROM matches WHERE id = ?", (match_id,)
    ).fetchone()["status"]
    assert status == "rejected"


def test_invalid_decision_is_refused(conn, settings):
    _run(conn, settings)
    match_id = pending(conn)[0]["id"]
    with pytest.raises(ValueError, match="decision must be one of"):
        decide(conn, match_id, "maybe", reviewer="tester")


def test_reviewing_a_published_match_is_refused(conn, settings):
    _run(conn, settings)
    match_id = pending(conn)[0]["id"]
    conn.execute("UPDATE matches SET status = 'published' WHERE id = ?", (match_id,))
    conn.commit()
    with pytest.raises(ValueError, match="can no longer be reviewed"):
        decide(conn, match_id, "approved", reviewer="tester")


def test_review_queue_orders_urgent_first(conn, settings):
    _run(conn, settings)
    conn.execute("UPDATE matches SET urgency = 'low', relevance = 90")
    conn.execute(
        "UPDATE matches SET urgency = 'high', relevance = 10 WHERE id = "
        "(SELECT MAX(id) FROM matches)"
    )
    conn.commit()
    queue = pending(conn)
    assert queue[0]["urgency"] == "high"


def test_review_deck_is_self_contained(conn, settings, tmp_path):
    _run(conn, settings)
    out = build_review_deck(pending(conn), tmp_path / "deck.html")
    html = out.read_text(encoding="utf-8")
    assert "<!doctype html>" in html
    # No external requests of any kind.
    assert "http://" not in html.replace("http://adaptivecards.io", "")
    assert "src=" not in html
    assert "tau review approve" in html


def test_review_deck_escapes_hostile_content(conn, settings, tmp_path):
    _run(conn, settings)
    conn.execute(
        "UPDATE matches SET change_summary = ? WHERE id = (SELECT MIN(id) FROM matches)",
        ("<img src=x onerror=alert(1)>",),
    )
    conn.commit()
    html = build_review_deck(pending(conn), tmp_path / "deck.html").read_text(
        encoding="utf-8"
    )
    # Source text reaches the page only inside a JSON data blob with "<" escaped,
    # so a "</script>" breakout is impossible, and it is rendered via textContent.
    assert "<img src=x onerror" not in html
    assert "\\u003cimg src=x onerror" in html


def _first_notification(conn, settings) -> int:
    from tau.review import approve_all

    approve_all(conn, reviewer="tester")
    settings.dry_run = True
    publish(conn, settings, actor="tester")
    row = conn.execute(
        "SELECT id FROM notifications WHERE status != 'blocked' LIMIT 1"
    ).fetchone()
    return int(row["id"])


def test_feedback_round_trip(conn, settings):
    _run(conn, settings)
    notification_id = _first_notification(conn, settings)
    feedback_mod.record(
        conn, notification_id, "relevant", user_ref="consultant.a", note="useful"
    )
    row = conn.execute("SELECT verdict, user_ref FROM feedback").fetchone()
    assert row["verdict"] == "relevant"
    assert row["user_ref"] == "consultant.a"


def test_unknown_verdict_is_refused(conn, settings):
    _run(conn, settings)
    notification_id = _first_notification(conn, settings)
    with pytest.raises(ValueError, match="verdict must be one of"):
        feedback_mod.record(conn, notification_id, "meh")


def test_feedback_on_unknown_notification_is_refused(conn):
    with pytest.raises(ValueError, match="no notification with id"):
        feedback_mod.record(conn, 9999, "relevant")


def test_latest_verdict_wins(conn, settings):
    _run(conn, settings)
    notification_id = _first_notification(conn, settings)
    feedback_mod.record(conn, notification_id, "not_relevant")
    feedback_mod.record(conn, notification_id, "relevant")
    labelled = feedback_mod.labelled_matches(conn)
    assert len(labelled) == 1
    assert labelled[0]["verdict"] == "relevant"


def test_threshold_tuning_declines_on_thin_data(conn, settings):
    _run(conn, settings)
    notification_id = _first_notification(conn, settings)
    feedback_mod.record(conn, notification_id, "relevant")
    result = feedback_mod.suggest_threshold(conn, current=60)
    assert result["confident"] is False
    assert result["suggested_threshold"] == 60
    assert "too few" in result["note"]


def test_threshold_tuning_uses_feedback_when_available(conn, settings):
    """Synthesise enough labels to check the sweep picks a separating threshold."""
    _run(conn, settings)
    from tau.review import approve_all

    approve_all(conn, reviewer="tester")
    settings.dry_run = True
    publish(conn, settings, actor="tester")

    run_id = conn.execute("SELECT MIN(id) AS r FROM runs").fetchone()["r"]
    for index in range(30):
        # Relevance 80 -> genuinely relevant, relevance 20 -> unwanted.
        high = index % 2 == 0
        conn.execute(
            "INSERT INTO source_items (source_id, title, fetched_at, content_hash)"
            " VALUES ('src-fixture', ?, '2026-01-01', ?)",
            (f"Synthetic item {index}", f"hash-{index}"),
        )
        item_id = conn.execute("SELECT last_insert_rowid() AS i").fetchone()["i"]
        conn.execute(
            "INSERT INTO matches (run_id, source_item_id, project_id, change_summary,"
            " relevance, urgency, confidence, reason, model, prompt_version, status,"
            " created_at) VALUES (?, ?, 'pr-conv', 'synthetic', ?, 'low', 'high',"
            " 'synthetic', 'test', 'v', 'published', '2026-01-01')",
            (run_id, item_id, 80 if high else 20),
        )
        new_match = conn.execute("SELECT last_insert_rowid() AS i").fetchone()["i"]
        conn.execute(
            "INSERT INTO notifications (match_id, channel_id, cadence, status,"
            " dedup_key, content_hash, created_at)"
            " VALUES (?, 'chan-finance', 'immediate', 'sent', ?, 'h', '2026-01-01')",
            (new_match, f"synthetic-{index}"),
        )
        notification = conn.execute("SELECT last_insert_rowid() AS i").fetchone()["i"]
        conn.execute(
            "INSERT INTO feedback (notification_id, verdict, created_at)"
            " VALUES (?, ?, '2026-01-01')",
            (notification, "relevant" if high else "not_relevant"),
        )
    conn.commit()

    result = feedback_mod.suggest_threshold(conn, current=10)
    assert result["confident"] is True
    assert 25 <= result["suggested_threshold"] <= 80


def test_stats_reports_the_pilot_metrics(conn, settings):
    _run(conn, settings)
    notification_id = _first_notification(conn, settings)
    feedback_mod.record(conn, notification_id, "relevant")
    summary = stats(conn)
    assert summary["items_ingested"] == 3
    assert summary["precision"] == 1.0
    assert summary["authorisation_blocks"] >= 1
    assert summary["review"]["decisions"] > 0


def test_health_surfaces_failed_sources(conn, settings):
    conn.execute(
        "INSERT INTO sources (id, name, kind, priority, poll_hours, enabled,"
        " config_json) VALUES ('broken', 'Broken', 'fixture', 0, 0, 1, ?)",
        ('{"file": "nope.json"}',),
    )
    conn.commit()
    _run(conn, settings)
    report = health(conn)
    assert any(entry["source_id"] == "broken" for entry in report["failing_sources"])
