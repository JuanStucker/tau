from __future__ import annotations

import json

from tau.delivery import build_single_card, publish, wrap_for_webhook
from tau.pipeline import run_pipeline
from tau.registry import active_projects, topics_by_id
from tau.review import approve_all, decide, pending
from tau.stub import StubClassifier


def _prepare(conn, settings, *, approve: bool = True) -> None:
    settings.relevance_threshold = 0
    run_pipeline(
        conn,
        settings,
        StubClassifier(active_projects(conn), topics_by_id(conn)),
        force=True,
    )
    if approve:
        approve_all(conn, reviewer="tester")


def test_nothing_is_sent_without_approval(conn, settings):
    _prepare(conn, settings, approve=False)
    settings.dry_run = True
    report = publish(conn, settings, actor="tester")
    assert report.sent == 0
    assert report.messages == 0
    assert conn.execute("SELECT COUNT(*) FROM notifications").fetchone()[0] == 0


def test_unauthorised_channel_is_blocked(conn, settings):
    """PRJ-903 is in cc-banking; the only channel grants cc-finance."""
    _prepare(conn, settings)
    settings.dry_run = True
    publish(conn, settings, actor="tester")

    blocked = conn.execute(
        "SELECT n.id, m.project_id, n.last_error FROM notifications n"
        " JOIN matches m ON m.id = n.match_id WHERE n.status = 'blocked'"
    ).fetchall()
    banking = [row for row in blocked if row["project_id"] == "pr-bank"]
    assert banking, "cc-banking project was not blocked from the cc-finance channel"
    assert "not authorised" in banking[0]["last_error"]

    # And it produced an audit trail.
    actions = [row["action"] for row in conn.execute("SELECT action FROM audit")]
    assert "delivery.blocked" in actions


def test_blocked_notifications_carry_no_payload(conn, settings):
    _prepare(conn, settings)
    settings.dry_run = True
    publish(conn, settings, actor="tester")
    rows = conn.execute(
        "SELECT payload_json FROM notifications WHERE status = 'blocked'"
    ).fetchall()
    assert rows
    for row in rows:
        assert json.loads(row["payload_json"]) == {}


def test_authorised_channel_receives_a_payload(conn, settings):
    _prepare(conn, settings)
    settings.dry_run = True
    publish(conn, settings, actor="tester")
    files = list(settings.outbox_dir.glob("*.json"))
    assert files, "no payload was written to the outbox"
    payload = json.loads(files[0].read_text(encoding="utf-8"))
    assert payload["type"] == "message"
    assert (
        payload["attachments"][0]["contentType"]
        == "application/vnd.microsoft.card.adaptive"
    )


def test_duplicate_publish_does_not_resend(conn, settings):
    _prepare(conn, settings)
    settings.dry_run = True
    publish(conn, settings, actor="tester")
    before = conn.execute("SELECT COUNT(*) FROM notifications").fetchone()[0]
    assert before > 0

    # Put the already-delivered matches back into the approved state and publish
    # again — the dedup key must stop a second notification.
    conn.execute(
        "UPDATE matches SET status = 'approved' WHERE status IN ('approved', 'published')"
    )
    conn.commit()
    second = publish(conn, settings, actor="tester")
    after = conn.execute("SELECT COUNT(*) FROM notifications").fetchone()[0]
    assert after == before
    assert second.skipped_duplicate > 0


def test_same_story_from_two_sources_is_ingested_once(conn, settings, fixtures_dir):
    """A syndicated announcement must not notify twice.

    The content hash covers title, summary and body but deliberately not the
    source, so the same announcement arriving through two approved feeds is one
    item.
    """
    import json
    import shutil

    shutil.copy(fixtures_dir / "items.json", fixtures_dir / "syndicated.json")
    payload = json.loads((fixtures_dir / "syndicated.json").read_text(encoding="utf-8"))
    # Same text, different feed identifiers and URLs.
    for entry in payload["items"]:
        entry["id"] = f"syndicated-{entry['id']}"
        entry["url"] = entry["url"].replace("example.invalid", "mirror.invalid")
    (fixtures_dir / "syndicated.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )
    conn.execute(
        "INSERT INTO sources (id, name, kind, priority, poll_hours, enabled,"
        " config_json) VALUES ('src-mirror', 'Mirror feed', 'fixture', 2, 0, 1, ?)",
        ('{"file": "syndicated.json"}',),
    )
    conn.commit()

    report = run_pipeline(
        conn,
        settings,
        StubClassifier(active_projects(conn), topics_by_id(conn)),
        force=True,
    )
    assert report.items_found == 6, "both feeds were read"
    assert report.items_new == 3, "but only three distinct items were stored"


def test_card_contains_every_required_field(conn, settings):
    _prepare(conn, settings)
    match = dict(
        conn.execute(
            "SELECT m.*, si.url AS item_url, si.published_at, s.name AS source_name,"
            " p.name AS project_name, c.name AS client_name"
            " FROM matches m JOIN source_items si ON si.id = m.source_item_id"
            " JOIN sources s ON s.id = si.source_id"
            " JOIN projects p ON p.id = m.project_id"
            " JOIN clients c ON c.id = p.client_id LIMIT 1"
        ).fetchone()
    )
    rendered = json.dumps(wrap_for_webhook(build_single_card(match)))

    assert match["change_summary"] in rendered      # what changed
    assert match["reason"] in rendered              # why it is relevant
    assert match["project_name"] in rendered        # affected project
    assert match["client_name"] in rendered
    assert match["source_name"] in rendered         # source
    assert match["confidence"] in rendered          # confidence level
    assert match["model"] in rendered               # provenance
    if match["item_url"]:
        assert match["item_url"] in rendered        # source link
    if match["published_at"]:
        assert match["published_at"] in rendered    # publication date


def test_uncertainty_is_flagged_on_the_card(conn, settings):
    _prepare(conn, settings)
    match = dict(
        conn.execute(
            "SELECT m.*, si.url AS item_url, si.published_at, s.name AS source_name,"
            " p.name AS project_name, c.name AS client_name"
            " FROM matches m JOIN source_items si ON si.id = m.source_item_id"
            " JOIN sources s ON s.id = si.source_id"
            " JOIN projects p ON p.id = m.project_id"
            " JOIN clients c ON c.id = p.client_id LIMIT 1"
        ).fetchone()
    )
    match["uncertain"] = 1
    rendered = json.dumps(build_single_card(match))
    assert "does not confirm" in rendered


def test_reviewer_edits_reach_the_card(conn, settings):
    _prepare(conn, settings, approve=False)
    match_id = pending(conn)[0]["id"]
    decide(
        conn,
        match_id,
        "approved",
        reviewer="tester",
        summary="Reviewer-written summary",
        action="Reviewer-written action",
    )
    settings.dry_run = True
    publish(conn, settings, actor="tester")
    payload = "".join(
        path.read_text(encoding="utf-8") for path in settings.outbox_dir.glob("*.json")
    )
    assert "Reviewer-written summary" in payload
    assert "Reviewer-written action" in payload


def test_digest_cadence_batches_into_one_message(conn, settings):
    conn.execute("UPDATE channels SET cadence = 'weekly'")
    conn.commit()
    _prepare(conn, settings)
    settings.dry_run = True
    report = publish(conn, settings, actor="tester")

    files = list(settings.outbox_dir.glob("*.json"))
    assert len(files) == 1, "weekly cadence should produce a single digest message"
    card = json.loads(files[0].read_text(encoding="utf-8"))["attachments"][0]["content"]
    assert "Weekly update" in json.dumps(card["body"][0])
    # More than one update inside the single digest card.
    assert report.written_to_outbox >= 2


def test_dry_run_reports_nothing_as_sent(conn, settings):
    """A dry run must never claim delivery, and must leave work queued."""
    _prepare(conn, settings)
    settings.dry_run = True
    report = publish(conn, settings, actor="tester")
    assert report.sent == 0
    assert report.messages == 0
    assert report.written_to_outbox > 0
    statuses = {
        row["status"]
        for row in conn.execute("SELECT DISTINCT status FROM notifications")
    }
    assert "sent" not in statuses
    # Matches are not marked published, so a real publish can still deliver them.
    assert conn.execute(
        "SELECT COUNT(*) FROM matches WHERE status = 'published'"
    ).fetchone()[0] == 0
