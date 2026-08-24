"""Sync the YAML configuration into SQLite.

Configuration is the source of truth; the database is a working copy. Sync is
idempotent so ``tau sync`` can run before every pipeline run.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from .db import audit, utcnow


def sync_config(conn: sqlite3.Connection, cfg: dict[str, Any]) -> dict[str, int]:
    counts = {"clients": 0, "projects": 0, "topics": 0, "sources": 0, "channels": 0}

    for topic in cfg["topics"].get("topics", []):
        conn.execute(
            "INSERT INTO topics (id, name, competence_center, keywords_json)"
            " VALUES (?, ?, ?, ?)"
            " ON CONFLICT(id) DO UPDATE SET name=excluded.name,"
            " competence_center=excluded.competence_center,"
            " keywords_json=excluded.keywords_json",
            (
                topic["id"],
                topic["name"],
                topic.get("competence_center"),
                json.dumps(topic.get("keywords") or [], ensure_ascii=False),
            ),
        )
        counts["topics"] += 1

    for channel in cfg["channels"].get("channels", []):
        conn.execute(
            "INSERT INTO channels (id, name, kind, webhook_env, cadence, visibility_groups_json)"
            " VALUES (?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(id) DO UPDATE SET name=excluded.name, kind=excluded.kind,"
            " webhook_env=excluded.webhook_env, cadence=excluded.cadence,"
            " visibility_groups_json=excluded.visibility_groups_json",
            (
                channel["id"],
                channel["name"],
                channel.get("kind", "teams_workflow"),
                channel["webhook_env"],
                channel.get("cadence", "immediate"),
                json.dumps(channel.get("visibility_groups") or [], ensure_ascii=False),
            ),
        )
        counts["channels"] += 1

    for source in cfg["sources"].get("sources", []):
        conn.execute(
            "INSERT INTO sources (id, name, kind, url, priority, poll_hours, enabled, config_json)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(id) DO UPDATE SET name=excluded.name, kind=excluded.kind,"
            " url=excluded.url, priority=excluded.priority, poll_hours=excluded.poll_hours,"
            " enabled=excluded.enabled, config_json=excluded.config_json",
            (
                source["id"],
                source["name"],
                source["kind"],
                source.get("url"),
                int(source.get("priority", 5)),
                int(source.get("poll_hours", 168)),
                1 if source.get("enabled", True) else 0,
                json.dumps(source.get("config") or {}, ensure_ascii=False),
            ),
        )
        counts["sources"] += 1

    for client in cfg["clients"].get("clients", []):
        client_group = client.get("visibility_group")
        conn.execute(
            "INSERT INTO clients (id, name, visibility_group) VALUES (?, ?, ?)"
            " ON CONFLICT(id) DO UPDATE SET name=excluded.name,"
            " visibility_group=excluded.visibility_group",
            (client["id"], client["name"], client_group),
        )
        counts["clients"] += 1

        for project in client.get("projects", []):
            profile = {
                "industry": client.get("industry"),
                "sap_products": project.get("sap_products") or [],
                "sap_modules": project.get("sap_modules") or [],
                "technologies": project.get("technologies") or [],
                "regulatory_topics": project.get("regulatory_topics") or [],
                "phase": project.get("phase"),
                "go_live": project.get("go_live"),
                "notes": project.get("profile_notes"),
            }
            conn.execute(
                "INSERT INTO projects (id, client_id, ref, name, status, competence_center,"
                " owner_email, visibility_group, profile_json)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(id) DO UPDATE SET client_id=excluded.client_id,"
                " ref=excluded.ref, name=excluded.name, status=excluded.status,"
                " competence_center=excluded.competence_center,"
                " owner_email=excluded.owner_email,"
                " visibility_group=excluded.visibility_group,"
                " profile_json=excluded.profile_json",
                (
                    project["id"],
                    client["id"],
                    project["ref"],
                    project["name"],
                    project.get("status", "active"),
                    project.get("competence_center", client.get("competence_center", "")),
                    project.get("owner_email"),
                    project.get("visibility_group") or client_group,
                    json.dumps(profile, ensure_ascii=False, sort_keys=True),
                ),
            )
            counts["projects"] += 1

            conn.execute(
                "DELETE FROM project_topics WHERE project_id = ?", (project["id"],)
            )
            for topic_id in project.get("topics") or []:
                conn.execute(
                    "INSERT INTO project_topics (project_id, topic_id) VALUES (?, ?)",
                    (project["id"], topic_id),
                )

            conn.execute(
                "DELETE FROM project_channels WHERE project_id = ?", (project["id"],)
            )
            for channel_id in project.get("channels") or []:
                conn.execute(
                    "INSERT INTO project_channels (project_id, channel_id) VALUES (?, ?)",
                    (project["id"], channel_id),
                )

    audit(conn, actor="system", action="config.sync", **counts)
    conn.commit()
    return counts


def active_projects(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT p.*, c.name AS client_name FROM projects p"
        " JOIN clients c ON c.id = p.client_id"
        " WHERE p.status = 'active' ORDER BY p.ref"
    ).fetchall()
    projects = []
    for row in rows:
        project = dict(row)
        project["profile"] = json.loads(project.pop("profile_json"))
        project["topics"] = [
            r["topic_id"]
            for r in conn.execute(
                "SELECT topic_id FROM project_topics WHERE project_id = ?",
                (project["id"],),
            )
        ]
        projects.append(project)
    return projects


def topics_by_id(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    out = {}
    for row in conn.execute("SELECT * FROM topics"):
        topic = dict(row)
        topic["keywords"] = json.loads(topic.pop("keywords_json"))
        out[topic["id"]] = topic
    return out


def channels_for_project(
    conn: sqlite3.Connection, project_id: str
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT ch.* FROM channels ch"
        " JOIN project_channels pc ON pc.channel_id = ch.id"
        " WHERE pc.project_id = ?",
        (project_id,),
    ).fetchall()
    out = []
    for row in rows:
        channel = dict(row)
        channel["visibility_groups"] = json.loads(channel.pop("visibility_groups_json"))
        out.append(channel)
    return out


def due_sources(
    conn: sqlite3.Connection,
    force: bool = False,
    only_kinds: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Sources whose poll interval has elapsed (or all enabled ones if forced)."""
    from datetime import datetime, timedelta

    rows = conn.execute(
        "SELECT * FROM sources WHERE enabled = 1 ORDER BY priority ASC, id ASC"
    ).fetchall()
    now = datetime.fromisoformat(utcnow())
    out = []
    for row in rows:
        source = dict(row)
        source["config"] = json.loads(source.pop("config_json"))
        if only_kinds and source["kind"] not in only_kinds:
            continue
        if force or not source["last_checked"]:
            out.append(source)
            continue
        last = datetime.fromisoformat(source["last_checked"])
        if now - last >= timedelta(hours=source["poll_hours"]):
            out.append(source)
    return out
