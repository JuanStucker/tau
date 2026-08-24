"""SQLite storage. Schema is applied idempotently and versioned via
``PRAGMA user_version`` so upgrades stay explicit.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at    TEXT NOT NULL,
    finished_at   TEXT,
    status        TEXT NOT NULL,            -- running | ok | partial | failed
    trigger       TEXT NOT NULL,            -- schedule | manual
    notes         TEXT
);

CREATE TABLE IF NOT EXISTS sources (
    id            TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    kind          TEXT NOT NULL,            -- rss | atom | fixture
    url           TEXT,
    priority      INTEGER NOT NULL DEFAULT 5,
    poll_hours    INTEGER NOT NULL DEFAULT 168,
    enabled       INTEGER NOT NULL DEFAULT 1,
    config_json   TEXT NOT NULL DEFAULT '{}',
    last_checked  TEXT
);

CREATE TABLE IF NOT EXISTS source_checks (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id        INTEGER NOT NULL REFERENCES runs(id),
    source_id     TEXT NOT NULL REFERENCES sources(id),
    started_at    TEXT NOT NULL,
    finished_at   TEXT,
    status        TEXT NOT NULL,            -- ok | error | skipped
    items_found   INTEGER NOT NULL DEFAULT 0,
    items_new     INTEGER NOT NULL DEFAULT 0,
    error         TEXT
);

CREATE TABLE IF NOT EXISTS source_items (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id      TEXT NOT NULL REFERENCES sources(id),
    external_id    TEXT,
    url            TEXT,
    title          TEXT NOT NULL,
    summary        TEXT,
    body           TEXT,
    body_truncated INTEGER NOT NULL DEFAULT 0,
    published_at   TEXT,
    fetched_at     TEXT NOT NULL,
    content_hash   TEXT NOT NULL UNIQUE,
    version        INTEGER NOT NULL DEFAULT 1,
    raw_json       TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_source_items_source ON source_items(source_id, published_at);

CREATE TABLE IF NOT EXISTS clients (
    id               TEXT PRIMARY KEY,
    name             TEXT NOT NULL,
    visibility_group TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS projects (
    id               TEXT PRIMARY KEY,
    client_id        TEXT NOT NULL REFERENCES clients(id),
    ref              TEXT NOT NULL UNIQUE,   -- pseudonym sent to the LLM
    name             TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'active',
    competence_center TEXT NOT NULL,
    owner_email      TEXT,
    visibility_group TEXT NOT NULL,
    profile_json     TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS topics (
    id            TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    competence_center TEXT,
    keywords_json TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS project_topics (
    project_id TEXT NOT NULL REFERENCES projects(id),
    topic_id   TEXT NOT NULL REFERENCES topics(id),
    PRIMARY KEY (project_id, topic_id)
);

CREATE TABLE IF NOT EXISTS channels (
    id                     TEXT PRIMARY KEY,
    name                   TEXT NOT NULL,
    kind                   TEXT NOT NULL DEFAULT 'teams_workflow',
    webhook_env            TEXT NOT NULL,
    cadence                TEXT NOT NULL DEFAULT 'immediate',
    visibility_groups_json TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS project_channels (
    project_id TEXT NOT NULL REFERENCES projects(id),
    channel_id TEXT NOT NULL REFERENCES channels(id),
    PRIMARY KEY (project_id, channel_id)
);

CREATE TABLE IF NOT EXISTS candidates (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id          INTEGER NOT NULL REFERENCES runs(id),
    source_item_id  INTEGER NOT NULL REFERENCES source_items(id),
    project_id      TEXT NOT NULL REFERENCES projects(id),
    rule_score      REAL NOT NULL,
    matched_terms_json TEXT NOT NULL DEFAULT '[]',
    UNIQUE (run_id, source_item_id, project_id)
);

CREATE TABLE IF NOT EXISTS matches (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id             INTEGER NOT NULL REFERENCES runs(id),
    source_item_id     INTEGER NOT NULL REFERENCES source_items(id),
    project_id         TEXT NOT NULL REFERENCES projects(id),
    change_summary     TEXT NOT NULL,
    change_type        TEXT,
    effective_date     TEXT,
    relevance          INTEGER NOT NULL,
    urgency            TEXT NOT NULL,
    confidence         TEXT NOT NULL,
    uncertain          INTEGER NOT NULL DEFAULT 0,
    reason             TEXT NOT NULL,
    recommended_action TEXT,
    model              TEXT NOT NULL,
    prompt_version     TEXT NOT NULL,
    status             TEXT NOT NULL,       -- pending_review | approved | rejected | suppressed | published
    created_at         TEXT NOT NULL,
    UNIQUE (source_item_id, project_id)
);
CREATE INDEX IF NOT EXISTS idx_matches_status ON matches(status);

CREATE TABLE IF NOT EXISTS notifications (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    match_id     INTEGER NOT NULL REFERENCES matches(id),
    channel_id   TEXT NOT NULL REFERENCES channels(id),
    cadence      TEXT NOT NULL DEFAULT 'immediate',
    status       TEXT NOT NULL,             -- queued | sent | failed | blocked
    -- project_id:content_hash:channel_id — the constraint that makes duplicate
    -- notification of the same change structurally impossible.
    dedup_key    TEXT NOT NULL UNIQUE,
    content_hash TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at   TEXT NOT NULL,
    sent_at      TEXT,
    attempts     INTEGER NOT NULL DEFAULT 0,
    last_error   TEXT
);
CREATE INDEX IF NOT EXISTS idx_notifications_hash ON notifications(content_hash, status);

CREATE TABLE IF NOT EXISTS reviews (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    match_id        INTEGER NOT NULL REFERENCES matches(id),
    reviewer        TEXT NOT NULL,
    decision        TEXT NOT NULL,          -- approved | rejected
    edited_summary  TEXT,
    edited_action   TEXT,
    note            TEXT,
    decided_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS feedback (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    notification_id INTEGER NOT NULL REFERENCES notifications(id),
    user_ref        TEXT,
    verdict         TEXT NOT NULL,          -- relevant | not_relevant | already_known | wrong_project | wrong_recipient
    note            TEXT,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS llm_calls (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id            INTEGER REFERENCES runs(id),
    purpose           TEXT NOT NULL,
    model             TEXT NOT NULL,
    served_by_model   TEXT,
    prompt_version    TEXT NOT NULL,
    input_tokens      INTEGER NOT NULL DEFAULT 0,
    output_tokens     INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd          REAL NOT NULL DEFAULT 0,
    latency_ms        INTEGER,
    stop_reason       TEXT,
    error             TEXT,
    created_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    at           TEXT NOT NULL,
    actor        TEXT NOT NULL,
    action       TEXT NOT NULL,
    subject_type TEXT,
    subject_id   TEXT,
    detail_json  TEXT NOT NULL DEFAULT '{}'
);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.commit()


def schema_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def audit(
    conn: sqlite3.Connection,
    actor: str,
    action: str,
    subject_type: str | None = None,
    subject_id: str | int | None = None,
    **detail: Any,
) -> None:
    conn.execute(
        "INSERT INTO audit (at, actor, action, subject_type, subject_id, detail_json)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (
            utcnow(),
            actor,
            action,
            subject_type,
            None if subject_id is None else str(subject_id),
            json.dumps(detail, ensure_ascii=False, sort_keys=True),
        ),
    )


def start_run(conn: sqlite3.Connection, trigger: str) -> int:
    cur = conn.execute(
        "INSERT INTO runs (started_at, status, trigger) VALUES (?, 'running', ?)",
        (utcnow(), trigger),
    )
    conn.commit()
    return int(cur.lastrowid)


def finish_run(
    conn: sqlite3.Connection, run_id: int, status: str, notes: str | None = None
) -> None:
    conn.execute(
        "UPDATE runs SET finished_at = ?, status = ?, notes = ? WHERE id = ?",
        (utcnow(), status, notes, run_id),
    )
    conn.commit()
