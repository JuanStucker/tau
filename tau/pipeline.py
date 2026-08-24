"""The monitoring run: fetch -> deduplicate -> pre-filter -> classify -> queue.

A run never raises because of one bad source or one bad model call. Failures are
recorded against the source or the item and the run continues, ending in status
``partial`` so the owner can see something needs attention.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from typing import Any

from .config import Settings, confidence_at_least
from .db import audit, finish_run, start_run, utcnow
from .llm import Assessment, Classifier, LLMUnavailable
from .matching import prefilter
from .prompts import PROMPT_VERSION, build_system_prompt, build_user_message
from .registry import active_projects, due_sources, topics_by_id
from .sources import SourceError, fetch


@dataclass
class RunReport:
    run_id: int
    status: str = "ok"
    sources_checked: int = 0
    sources_failed: int = 0
    items_found: int = 0
    items_new: int = 0
    items_classified: int = 0
    items_skipped_by_rules: int = 0
    candidate_pairs: int = 0
    matches_created: int = 0
    matches_suppressed: int = 0
    duplicates_suppressed: int = 0
    refusals: int = 0
    llm_errors: int = 0
    cost_usd: float = 0.0
    problems: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        data = dict(self.__dict__)
        data["cost_usd"] = round(self.cost_usd, 4)
        return data


def _ingest(
    conn: sqlite3.Connection,
    settings: Settings,
    run_id: int,
    report: RunReport,
    *,
    force: bool = False,
    only_kinds: set[str] | None = None,
) -> list[int]:
    """Fetch every due source and insert unseen items. Returns new item ids."""
    new_item_ids: list[int] = []

    for source in due_sources(conn, force=force, only_kinds=only_kinds):
        report.sources_checked += 1
        cur = conn.execute(
            "INSERT INTO source_checks (run_id, source_id, started_at, status)"
            " VALUES (?, ?, ?, 'running')",
            (run_id, source["id"], utcnow()),
        )
        check_id = int(cur.lastrowid)
        conn.commit()

        try:
            items = fetch(
                source,
                timeout=settings.http_timeout,
                fixtures_dir=settings.fixtures_dir,
            )
        except SourceError as exc:
            report.sources_failed += 1
            report.problems.append(f"source {source['id']}: {exc}")
            conn.execute(
                "UPDATE source_checks SET finished_at = ?, status = 'error', error = ?"
                " WHERE id = ?",
                (utcnow(), str(exc), check_id),
            )
            conn.commit()
            continue

        found = len(items)
        inserted = 0
        for item in items[: settings.max_items_per_run]:
            body = item.body or ""
            truncated = False
            if len(body) > settings.max_body_chars:
                body = body[: settings.max_body_chars]
                truncated = True

            try:
                cur = conn.execute(
                    "INSERT INTO source_items (source_id, external_id, url, title,"
                    " summary, body, body_truncated, published_at, fetched_at,"
                    " content_hash, raw_json)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        item.source_id,
                        item.external_id,
                        item.url,
                        item.title,
                        item.summary,
                        body or None,
                        1 if truncated else 0,
                        item.published_at,
                        utcnow(),
                        item.content_hash(),
                        json.dumps(item.raw, ensure_ascii=False, sort_keys=True),
                    ),
                )
            except sqlite3.IntegrityError:
                # Same content hash: already seen, in this run or an earlier one.
                continue
            new_item_ids.append(int(cur.lastrowid))
            inserted += 1

        report.items_found += found
        report.items_new += inserted
        conn.execute(
            "UPDATE source_checks SET finished_at = ?, status = 'ok',"
            " items_found = ?, items_new = ? WHERE id = ?",
            (utcnow(), found, inserted, check_id),
        )
        conn.execute(
            "UPDATE sources SET last_checked = ? WHERE id = ?",
            (utcnow(), source["id"]),
        )
        conn.commit()

    return new_item_ids


def _load_items(conn: sqlite3.Connection, item_ids: list[int]) -> list[dict[str, Any]]:
    if not item_ids:
        return []
    placeholders = ",".join("?" * len(item_ids))
    rows = conn.execute(
        f"SELECT si.*, s.name AS source_name FROM source_items si"
        f" JOIN sources s ON s.id = si.source_id"
        f" WHERE si.id IN ({placeholders}) ORDER BY si.id",
        item_ids,
    ).fetchall()
    return [dict(row) for row in rows]


def _already_notified(
    conn: sqlite3.Connection, project_id: str, content_hash: str
) -> bool:
    """True if this project has already been told about this exact content.

    Only sent or queued notifications count — a blocked one means the team never
    saw it, so a correctly-routed retry should still be allowed through.
    """
    row = conn.execute(
        "SELECT 1 FROM notifications n JOIN matches m ON m.id = n.match_id"
        " WHERE m.project_id = ? AND n.content_hash = ?"
        " AND n.status IN ('sent', 'queued') LIMIT 1",
        (project_id, content_hash),
    ).fetchone()
    return row is not None


def _persist_match(
    conn: sqlite3.Connection,
    *,
    run_id: int,
    item: dict[str, Any],
    project: dict[str, Any],
    change: dict[str, Any],
    assessment: dict[str, Any],
    model: str,
    status: str,
) -> int | None:
    try:
        cur = conn.execute(
            "INSERT INTO matches (run_id, source_item_id, project_id, change_summary,"
            " change_type, effective_date, relevance, urgency, confidence, uncertain,"
            " reason, recommended_action, model, prompt_version, status, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                item["id"],
                project["id"],
                change.get("change_summary", ""),
                change.get("change_type"),
                change.get("effective_date"),
                max(0, min(100, int(assessment.get("relevance", 0)))),
                assessment.get("urgency", "low"),
                assessment.get("confidence", "low"),
                1 if assessment.get("uncertain") else 0,
                assessment.get("reason", ""),
                assessment.get("recommended_action"),
                model,
                PROMPT_VERSION,
                status,
                utcnow(),
            ),
        )
        return int(cur.lastrowid)
    except sqlite3.IntegrityError:
        # This (item, project) pair was already assessed in an earlier run.
        return None


def run_pipeline(
    conn: sqlite3.Connection,
    settings: Settings,
    classifier: Classifier,
    *,
    trigger: str = "manual",
    limit: int | None = None,
    force: bool = False,
    only_kinds: set[str] | None = None,
) -> RunReport:
    run_id = start_run(conn, trigger)
    report = RunReport(run_id=run_id)

    projects = active_projects(conn)
    topics = topics_by_id(conn)
    if not projects:
        finish_run(conn, run_id, "failed", "no active projects configured")
        report.status = "failed"
        report.problems.append("no active projects configured")
        return report

    projects_by_ref = {p["ref"]: p for p in projects}
    system_prompt = build_system_prompt(projects)

    new_item_ids = _ingest(
        conn, settings, run_id, report, force=force, only_kinds=only_kinds
    )
    items = _load_items(conn, new_item_ids)
    if limit is not None:
        items = items[:limit]

    for item in items:
        candidates = prefilter(item, projects, topics, min_hits=settings.min_rule_hits)
        if not candidates:
            report.items_skipped_by_rules += 1
            continue

        for candidate in candidates:
            conn.execute(
                "INSERT OR IGNORE INTO candidates (run_id, source_item_id, project_id,"
                " rule_score, matched_terms_json) VALUES (?, ?, ?, ?, ?)",
                (
                    run_id,
                    item["id"],
                    candidate.project_id,
                    candidate.rule_score,
                    json.dumps(candidate.matched_terms, ensure_ascii=False),
                ),
            )
        report.candidate_pairs += len(candidates)
        conn.commit()

        # Skip pairs already notified for this exact content.
        pending = [
            c
            for c in candidates
            if not _already_notified(conn, c.project_id, item["content_hash"])
        ]
        report.duplicates_suppressed += len(candidates) - len(pending)
        if not pending:
            continue

        user_message = build_user_message(
            item,
            [c.project_ref for c in pending],
            max_body_chars=settings.max_body_chars,
        )
        try:
            result: Assessment = classifier.classify(
                system_prompt, user_message, run_id=run_id
            )
        except LLMUnavailable as exc:
            report.problems.append(f"model unavailable: {exc}")
            report.status = "failed"
            finish_run(conn, run_id, "failed", str(exc))
            return report

        report.items_classified += 1
        report.cost_usd += result.cost_usd

        if result.refused:
            report.refusals += 1
            report.problems.append(
                f"item {item['id']} ({item['title'][:60]!r}) was declined by the "
                "safety classifier and needs manual assessment"
            )
            audit(
                conn,
                actor="system",
                action="classify.refused",
                subject_type="source_item",
                subject_id=item["id"],
                detail=result.error,
            )
            conn.commit()
            continue
        if not result.ok:
            report.llm_errors += 1
            report.problems.append(f"item {item['id']}: {result.error}")
            continue

        change = result.data or {}
        assessments = change.get("assessments") or []
        seen_refs: set[str] = set()
        for assessment in assessments:
            ref = assessment.get("project_ref")
            project = projects_by_ref.get(ref)
            if project is None:
                report.problems.append(
                    f"item {item['id']}: model returned unknown project ref {ref!r}"
                )
                continue
            if ref in seen_refs:
                continue
            seen_refs.add(ref)

            relevance = max(0, min(100, int(assessment.get("relevance", 0))))
            confident_enough = confidence_at_least(
                str(assessment.get("confidence", "low")), settings.min_confidence
            )
            relevant = bool(assessment.get("relevant"))
            keep = (
                relevant
                and relevance >= settings.relevance_threshold
                and confident_enough
            )
            status = "pending_review" if keep else "suppressed"

            match_id = _persist_match(
                conn,
                run_id=run_id,
                item=item,
                project=project,
                change=change,
                assessment=assessment,
                model=result.served_by_model or settings.model,
                status=status,
            )
            if match_id is None:
                continue
            if keep:
                report.matches_created += 1
            else:
                report.matches_suppressed += 1
        conn.commit()

    if report.sources_failed or report.llm_errors or report.refusals:
        report.status = "partial"
    finish_run(
        conn,
        run_id,
        report.status,
        json.dumps(report.problems[:20], ensure_ascii=False) if report.problems else None,
    )
    audit(conn, actor="system", action="run.finished", **report.as_dict())
    conn.commit()
    return report
