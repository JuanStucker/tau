"""Microsoft Teams delivery via Workflow webhooks.

Two things happen here that matter more than the card markup:

* **Authorisation is enforced before send, not assumed.** A match may only reach a
  channel whose ``visibility_groups`` include the project's group. A mismatch
  produces a ``blocked`` notification and an audit record — it is never sent and
  never silently dropped.
* **Dedup is a database constraint.** ``notifications.dedup_key`` is
  ``project_id:content_hash`` and is UNIQUE, so the same change cannot notify the
  same project twice even if runs overlap or a publish is retried.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from .config import Settings
from .db import audit, utcnow
from .sources import safe_url

URGENCY_STYLE = {"high": "attention", "medium": "warning", "low": "good"}
CHANGE_TYPE_LABEL = {
    "regulatory": "Regulatory",
    "product_release": "Product release",
    "deprecation": "Deprecation",
    "security": "Security",
    "roadmap": "Roadmap",
    "guidance": "Guidance",
    "other": "Update",
}


class DeliveryError(RuntimeError):
    pass


@dataclass
class PublishReport:
    sent: int = 0
    blocked: int = 0
    failed: int = 0
    skipped_duplicate: int = 0
    messages: int = 0
    # Notifications prepared but deliberately not delivered — dry run, or no
    # webhook configured. They stay queued and are picked up by the next publish.
    written_to_outbox: int = 0
    problems: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


def _approved_matches(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT m.*, si.title AS item_title, si.url AS item_url,
               si.published_at, si.content_hash, s.name AS source_name,
               p.name AS project_name, p.ref AS project_ref,
               p.visibility_group, p.owner_email,
               c.name AS client_name,
               r.edited_summary, r.edited_action
        FROM matches m
        JOIN source_items si ON si.id = m.source_item_id
        JOIN sources s ON s.id = si.source_id
        JOIN projects p ON p.id = m.project_id
        JOIN clients c ON c.id = p.client_id
        LEFT JOIN reviews r ON r.match_id = m.id
        WHERE m.status = 'approved'
        ORDER BY m.relevance DESC, m.id ASC
        """
    ).fetchall()
    return [dict(row) for row in rows]


def build_card_body(match: dict[str, Any]) -> list[dict[str, Any]]:
    """The visual block for a single update. Reused by single and digest cards."""
    summary = match.get("edited_summary") or match["change_summary"]
    action = match.get("edited_action") or match.get("recommended_action")
    urgency = match.get("urgency", "low")
    label = CHANGE_TYPE_LABEL.get(match.get("change_type") or "other", "Update")

    body: list[dict[str, Any]] = [
        {
            "type": "ColumnSet",
            "columns": [
                {
                    "type": "Column",
                    "width": "auto",
                    "items": [
                        {
                            "type": "TextBlock",
                            "text": label.upper(),
                            "weight": "Bolder",
                            "size": "Small",
                            "color": URGENCY_STYLE.get(urgency, "default"),
                            "spacing": "None",
                        }
                    ],
                },
                {
                    "type": "Column",
                    "width": "stretch",
                    "items": [
                        {
                            "type": "TextBlock",
                            "text": f"{urgency} urgency · confidence {match.get('confidence', 'low')}",
                            "size": "Small",
                            "isSubtle": True,
                            "horizontalAlignment": "Right",
                            "spacing": "None",
                        }
                    ],
                },
            ],
        },
        {
            "type": "TextBlock",
            "text": summary,
            "weight": "Bolder",
            "size": "Medium",
            "wrap": True,
        },
        {
            "type": "FactSet",
            "facts": [
                {
                    "title": "Project",
                    "value": f"{match['project_name']} ({match['client_name']})",
                },
                {"title": "Source", "value": match.get("source_name") or "—"},
                {"title": "Published", "value": match.get("published_at") or "not stated"},
                {
                    "title": "Effective",
                    "value": match.get("effective_date") or "not stated",
                },
            ],
        },
        {
            "type": "TextBlock",
            "text": f"**Why this reached you** — {match['reason']}",
            "wrap": True,
        },
    ]

    if action:
        body.append(
            {
                "type": "TextBlock",
                "text": f"**Suggested next step** — {action}",
                "wrap": True,
            }
        )
    if match.get("uncertain"):
        body.append(
            {
                "type": "TextBlock",
                "text": (
                    "⚠ This assessment rests on an assumption the source does not "
                    "confirm. Verify before acting on it."
                ),
                "wrap": True,
                "size": "Small",
                "color": "warning",
            }
        )
    body.append(
        {
            "type": "TextBlock",
            "text": (
                f"Assessed automatically ({match['model']} / {match['prompt_version']}, "
                f"relevance {match['relevance']}). Reviewed before sending."
            ),
            "wrap": True,
            "size": "Small",
            "isSubtle": True,
        }
    )
    return body


def build_single_card(match: dict[str, Any]) -> dict[str, Any]:
    card: dict[str, Any] = {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": "1.4",
        "body": build_card_body(match),
    }
    url = safe_url(match.get("item_url"))
    if url:
        card["actions"] = [
            {"type": "Action.OpenUrl", "title": "Open the source", "url": url}
        ]
    return card


def build_digest_card(matches: list[dict[str, Any]], cadence: str) -> dict[str, Any]:
    heading = {"daily": "Daily update", "weekly": "Weekly update"}.get(
        cadence, "Update"
    )
    body: list[dict[str, Any]] = [
        {
            "type": "TextBlock",
            "text": f"{heading} — {len(matches)} item{'s' if len(matches) != 1 else ''}",
            "weight": "Bolder",
            "size": "Large",
            "wrap": True,
        }
    ]
    for index, match in enumerate(matches):
        container: dict[str, Any] = {
            "type": "Container",
            "separator": index > 0,
            "spacing": "Medium",
            "items": build_card_body(match),
        }
        url = safe_url(match.get("item_url"))
        if url:
            container["items"].append(
                {
                    "type": "ActionSet",
                    "actions": [
                        {
                            "type": "Action.OpenUrl",
                            "title": "Open the source",
                            "url": url,
                        }
                    ],
                }
            )
        body.append(container)
    return {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": "1.4",
        "body": body,
    }


def wrap_for_webhook(card: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "message",
        "attachments": [
            {
                "contentType": "application/vnd.microsoft.card.adaptive",
                "contentUrl": None,
                "content": card,
            }
        ],
    }


def _post(
    url: str, payload: dict[str, Any], *, settings: Settings
) -> None:
    """POST with exponential backoff. Only transient failures are retried."""
    delay = 1.0
    last_error: str | None = None
    for attempt in range(1, settings.delivery_max_attempts + 1):
        try:
            response = httpx.post(url, json=payload, timeout=settings.http_timeout)
        except httpx.HTTPError as exc:
            last_error = f"transport error: {exc}"
        else:
            if response.status_code < 300:
                return
            if 400 <= response.status_code < 500 and response.status_code != 429:
                # Malformed payload or revoked webhook — retrying will not help.
                raise DeliveryError(
                    f"webhook rejected the message with HTTP {response.status_code}: "
                    f"{response.text[:300]}"
                )
            last_error = f"HTTP {response.status_code}: {response.text[:300]}"
        if attempt < settings.delivery_max_attempts:
            time.sleep(delay)
            delay *= 2
    raise DeliveryError(
        f"giving up after {settings.delivery_max_attempts} attempts: {last_error}"
    )


def _channel_authorised(channel: dict[str, Any], match: dict[str, Any]) -> bool:
    return match["visibility_group"] in channel["visibility_groups"]


def publish(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    actor: str,
    cadence: str | None = None,
) -> PublishReport:
    """Send approved matches to their authorised channels."""
    from .registry import channels_for_project

    report = PublishReport()
    settings.outbox_dir.mkdir(parents=True, exist_ok=True)

    # (channel_id, cadence) -> [(notification_id, match)]
    groups: dict[tuple[str, str], list[tuple[int, dict[str, Any]]]] = {}
    channels_by_id: dict[str, dict[str, Any]] = {}

    for match in _approved_matches(conn):
        channels = channels_for_project(conn, match["project_id"])
        if not channels:
            report.problems.append(
                f"match {match['id']} ({match['project_name']}) has no channel mapped"
            )
            continue

        for channel in channels:
            if cadence and channel["cadence"] != cadence:
                continue
            channels_by_id[channel["id"]] = channel
            dedup_key = (
                f"{match['project_id']}:{match['content_hash']}:{channel['id']}"
            )

            if not _channel_authorised(channel, match):
                conn.execute(
                    "INSERT OR IGNORE INTO notifications (match_id, channel_id, cadence,"
                    " status, dedup_key, content_hash, payload_json, created_at, last_error)"
                    " VALUES (?, ?, ?, 'blocked', ?, ?, '{}', ?, ?)",
                    (
                        match["id"],
                        channel["id"],
                        channel["cadence"],
                        dedup_key,
                        match["content_hash"],
                        utcnow(),
                        "channel is not authorised for this project's visibility group",
                    ),
                )
                audit(
                    conn,
                    actor=actor,
                    action="delivery.blocked",
                    subject_type="match",
                    subject_id=match["id"],
                    channel=channel["id"],
                    visibility_group=match["visibility_group"],
                    channel_groups=channel["visibility_groups"],
                )
                report.blocked += 1
                report.problems.append(
                    f"blocked: match {match['id']} -> channel {channel['id']} "
                    f"(project group {match['visibility_group']!r} not granted)"
                )
                conn.commit()
                continue

            try:
                cur = conn.execute(
                    "INSERT INTO notifications (match_id, channel_id, cadence, status,"
                    " dedup_key, content_hash, payload_json, created_at)"
                    " VALUES (?, ?, ?, 'queued', ?, ?, '{}', ?)",
                    (
                        match["id"],
                        channel["id"],
                        channel["cadence"],
                        dedup_key,
                        match["content_hash"],
                        utcnow(),
                    ),
                )
            except sqlite3.IntegrityError:
                report.skipped_duplicate += 1
                continue
            groups.setdefault((channel["id"], channel["cadence"]), []).append(
                (int(cur.lastrowid), match)
            )
    conn.commit()

    for (channel_id, channel_cadence), entries in groups.items():
        channel = channels_by_id[channel_id]
        webhook_url = os.environ.get(channel["webhook_env"], "")

        if channel_cadence == "immediate":
            batches = [[entry] for entry in entries]
        else:
            batches = [entries]

        for batch in batches:
            matches = [m for _, m in batch]
            card = (
                build_single_card(matches[0])
                if channel_cadence == "immediate"
                else build_digest_card(matches, channel_cadence)
            )
            payload = wrap_for_webhook(card)
            payload_json = json.dumps(payload, ensure_ascii=False)
            ids = [nid for nid, _ in batch]

            if settings.dry_run or not webhook_url:
                reason = "dry run" if settings.dry_run else "no webhook configured"
                path = settings.outbox_dir / f"{channel_id}-{ids[0]}.json"
                path.write_text(payload_json, encoding="utf-8")
                for nid in ids:
                    conn.execute(
                        "UPDATE notifications SET status = 'queued', payload_json = ?,"
                        " last_error = ? WHERE id = ?",
                        (payload_json, f"not sent ({reason}); written to {path}", nid),
                    )
                report.written_to_outbox += len(ids)
                report.problems.append(
                    f"channel {channel_id}: not sent ({reason}); payload at {path}"
                )
                conn.commit()
                continue

            try:
                _post(webhook_url, payload, settings=settings)
            except DeliveryError as exc:
                for nid in ids:
                    conn.execute(
                        "UPDATE notifications SET status = 'failed', payload_json = ?,"
                        " attempts = attempts + 1, last_error = ? WHERE id = ?",
                        (payload_json, str(exc), nid),
                    )
                report.failed += len(ids)
                report.problems.append(f"channel {channel_id}: {exc}")
                conn.commit()
                continue

            now = utcnow()
            for nid in ids:
                conn.execute(
                    "UPDATE notifications SET status = 'sent', payload_json = ?,"
                    " attempts = attempts + 1, sent_at = ?, last_error = NULL"
                    " WHERE id = ?",
                    (payload_json, now, nid),
                )
            for _, match in batch:
                conn.execute(
                    "UPDATE matches SET status = 'published' WHERE id = ?",
                    (match["id"],),
                )
            report.sent += len(ids)
            report.messages += 1
            audit(
                conn,
                actor=actor,
                action="delivery.sent",
                subject_type="channel",
                subject_id=channel_id,
                notifications=ids,
                cadence=channel_cadence,
            )
            conn.commit()

    return report
