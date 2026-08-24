"""Review queue.

Manual approval is the MVP gate: nothing reaches a Teams channel without a
human decision. Reviewers can approve, reject, or approve with an edited summary
or action, and every decision is recorded against the match.

``build_review_deck`` renders the queue as the swipeable card surface described
in the spec. It is a local, self-contained HTML file — no network calls, no data
leaves the machine — intended for the pilot review step and for showing the
recipient-side format to stakeholders.
"""

from __future__ import annotations

import html
import json
import sqlite3
from pathlib import Path
from typing import Any

from .db import audit, utcnow

VALID_DECISIONS = {"approved", "rejected"}


def pending(conn: sqlite3.Connection, limit: int | None = None) -> list[dict[str, Any]]:
    sql = """
        SELECT m.*, si.title AS item_title, si.url AS item_url, si.published_at,
               s.name AS source_name, p.name AS project_name, p.ref AS project_ref,
               p.owner_email, c.name AS client_name
        FROM matches m
        JOIN source_items si ON si.id = m.source_item_id
        JOIN sources s ON s.id = si.source_id
        JOIN projects p ON p.id = m.project_id
        JOIN clients c ON c.id = p.client_id
        WHERE m.status = 'pending_review'
        ORDER BY (m.urgency = 'high') DESC, m.relevance DESC, m.id ASC
    """
    if limit:
        sql += f" LIMIT {int(limit)}"
    return [dict(row) for row in conn.execute(sql)]


def decide(
    conn: sqlite3.Connection,
    match_id: int,
    decision: str,
    *,
    reviewer: str,
    summary: str | None = None,
    action: str | None = None,
    note: str | None = None,
) -> None:
    if decision not in VALID_DECISIONS:
        raise ValueError(
            f"decision must be one of {sorted(VALID_DECISIONS)}, got {decision!r}"
        )
    row = conn.execute(
        "SELECT status FROM matches WHERE id = ?", (match_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"no match with id {match_id}")
    if row["status"] not in {"pending_review", "approved", "rejected"}:
        raise ValueError(
            f"match {match_id} is {row['status']!r} and can no longer be reviewed"
        )

    conn.execute("DELETE FROM reviews WHERE match_id = ?", (match_id,))
    conn.execute(
        "INSERT INTO reviews (match_id, reviewer, decision, edited_summary,"
        " edited_action, note, decided_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (match_id, reviewer, decision, summary, action, note, utcnow()),
    )
    conn.execute("UPDATE matches SET status = ? WHERE id = ?", (decision, match_id))
    audit(
        conn,
        actor=reviewer,
        action=f"review.{decision}",
        subject_type="match",
        subject_id=match_id,
        edited=bool(summary or action),
        note=note,
    )
    conn.commit()


def approve_all(conn: sqlite3.Connection, *, reviewer: str) -> int:
    ids = [row["id"] for row in conn.execute(
        "SELECT id FROM matches WHERE status = 'pending_review'"
    )]
    for match_id in ids:
        decide(conn, match_id, "approved", reviewer=reviewer, note="bulk approval")
    return len(ids)


# --- review deck -----------------------------------------------------------

_DECK_CSS = """
:root { color-scheme: light dark; --bg:#f6f6f4; --fg:#1c1c1a; --card:#ffffff;
  --muted:#6b6b66; --line:#e3e3df; --accent:#3d5a99; }
@media (prefers-color-scheme: dark) { :root { --bg:#141416; --fg:#ececea;
  --card:#1e1e21; --muted:#9a9a94; --line:#2e2e33; --accent:#8fa9dd; } }
* { box-sizing:border-box; }
body { margin:0; font:16px/1.55 -apple-system,Segoe UI,Roboto,sans-serif;
  background:var(--bg); color:var(--fg); display:flex; flex-direction:column;
  min-height:100vh; align-items:center; padding:24px 16px; }
header { width:100%; max-width:560px; display:flex; justify-content:space-between;
  align-items:baseline; margin-bottom:16px; }
h1 { font-size:17px; margin:0; font-weight:600; }
#counter { color:var(--muted); font-size:14px; font-variant-numeric:tabular-nums; }
#progress { width:100%; max-width:560px; display:flex; gap:4px; margin-bottom:16px; }
#progress span { flex:1; height:3px; border-radius:2px; background:var(--line); }
#progress span.done { background:var(--accent); }
.card { width:100%; max-width:560px; background:var(--card); border:1px solid var(--line);
  border-radius:16px; padding:24px; box-shadow:0 1px 3px rgba(0,0,0,.06); }
.badge { display:inline-block; font-size:11px; letter-spacing:.08em; font-weight:700;
  text-transform:uppercase; padding:3px 8px; border-radius:999px;
  background:var(--accent); color:#fff; }
.meta { color:var(--muted); font-size:13px; margin-top:10px; }
.card h2 { font-size:20px; line-height:1.35; margin:14px 0 0; font-weight:600; }
dl { margin:18px 0 0; display:grid; grid-template-columns:auto 1fr; gap:6px 14px;
  font-size:14px; }
dt { color:var(--muted); }
dd { margin:0; }
.why { margin-top:18px; padding-top:16px; border-top:1px solid var(--line); font-size:15px; }
.why strong { display:block; font-size:12px; text-transform:uppercase;
  letter-spacing:.06em; color:var(--muted); margin-bottom:4px; font-weight:600; }
.warn { margin-top:14px; font-size:14px; padding:10px 12px; border-radius:8px;
  background:rgba(200,140,20,.14); }
.controls { display:flex; gap:10px; margin-top:22px; width:100%; max-width:560px; }
button { flex:1; padding:13px; font-size:15px; font-weight:600; border-radius:10px;
  border:1px solid var(--line); background:var(--card); color:var(--fg); cursor:pointer; }
button.yes { background:var(--accent); color:#fff; border-color:transparent; }
.hint { color:var(--muted); font-size:13px; margin-top:14px; text-align:center;
  max-width:560px; }
#out { width:100%; max-width:560px; margin-top:20px; }
#out pre { background:var(--card); border:1px solid var(--line); border-radius:10px;
  padding:14px; overflow-x:auto; font-size:13px; margin:8px 0 0; }
a { color:var(--accent); }
"""

_DECK_JS = """
const items = window.__TAU_ITEMS__;
const decisions = {};
let i = 0;

function esc(s){ const d=document.createElement('div'); d.textContent = s ?? ''; return d.innerHTML; }
// Defence in depth: URLs are already scheme-checked at ingest, but this page is
// also opened by hand on arbitrary databases.
function safeUrl(u){ return /^https?:\\/\\//i.test(u||'') ? u : null; }

function render(){
  const prog = document.getElementById('progress');
  prog.innerHTML = items.map((_,n)=>`<span class="${n<i?'done':''}"></span>`).join('');
  if (i >= items.length){ finish(); return; }
  const m = items[i];
  const url = safeUrl(m.item_url);
  document.getElementById('counter').textContent = `${i+1} of ${items.length}`;
  document.getElementById('card').innerHTML = `
    <span class="badge">${esc(m.change_type||'update')}</span>
    <div class="meta">${esc(m.urgency)} urgency · confidence ${esc(m.confidence)} · relevance ${esc(String(m.relevance))}</div>
    <h2>${esc(m.change_summary)}</h2>
    <dl>
      <dt>Project</dt><dd>${esc(m.project_name)} <span style="color:var(--muted)">(${esc(m.client_name)})</span></dd>
      <dt>Source</dt><dd>${url ? `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(m.source_name)}</a>` : esc(m.source_name)}</dd>
      <dt>Published</dt><dd>${esc(m.published_at||'not stated')}</dd>
      <dt>Effective</dt><dd>${esc(m.effective_date||'not stated')}</dd>
    </dl>
    <div class="why"><strong>Why this project</strong>${esc(m.reason)}</div>
    ${m.recommended_action ? `<div class="why"><strong>Suggested next step</strong>${esc(m.recommended_action)}</div>` : ''}
    ${m.uncertain ? `<div class="warn">This assessment rests on an assumption the source does not confirm.</div>` : ''}`;
}

function decide(d){
  if (i >= items.length) return;
  decisions[items[i].id] = d;
  i++;
  render();
}

function finish(){
  document.getElementById('counter').textContent = 'done';
  document.getElementById('card').innerHTML =
    '<h2 style="margin-top:0">Queue reviewed</h2><p class="meta">Run the commands below to record these decisions.</p>';
  document.querySelector('.controls').style.display = 'none';
  const approved = Object.keys(decisions).filter(k=>decisions[k]==='approved');
  const rejected = Object.keys(decisions).filter(k=>decisions[k]==='rejected');
  const lines = [];
  if (approved.length) lines.push(`tau review approve ${approved.join(' ')} --reviewer YOUR.NAME`);
  if (rejected.length) lines.push(`tau review reject ${rejected.join(' ')} --reviewer YOUR.NAME`);
  if (!lines.length) lines.push('# nothing decided');
  document.getElementById('out').innerHTML =
    `<strong style="font-size:13px">Copy into your terminal</strong><pre>${esc(lines.join('\\n'))}</pre>`;
}

document.addEventListener('keydown', e => {
  if (e.key === 'ArrowRight' || e.key === 'y') decide('approved');
  if (e.key === 'ArrowLeft'  || e.key === 'n') decide('rejected');
});
let touchX = null;
document.addEventListener('touchstart', e => { touchX = e.changedTouches[0].screenX; });
document.addEventListener('touchend', e => {
  if (touchX === null) return;
  const dx = e.changedTouches[0].screenX - touchX;
  if (Math.abs(dx) > 60) decide(dx > 0 ? 'approved' : 'rejected');
  touchX = null;
});
render();
"""


def build_review_deck(matches: list[dict[str, Any]], out_path: Path) -> Path:
    """Write a self-contained swipe/keyboard review deck to ``out_path``."""
    payload = json.dumps(
        [
            {
                key: match.get(key)
                for key in (
                    "id",
                    "change_summary",
                    "change_type",
                    "effective_date",
                    "relevance",
                    "urgency",
                    "confidence",
                    "uncertain",
                    "reason",
                    "recommended_action",
                    "project_name",
                    "client_name",
                    "source_name",
                    "item_url",
                    "published_at",
                )
            }
            for match in matches
        ],
        # ensure_ascii keeps U+2028/U+2029 out of the script block, and escaping
        # "<" makes a "</script>" breakout impossible even if a source item
        # contains one. Values are then written with textContent, never innerHTML
        # interpolation, so hostile source text cannot execute.
        ensure_ascii=True,
    ).replace("<", "\\u003c")
    doc = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Review queue — {len(matches)} pending</title>
<style>{_DECK_CSS}</style></head>
<body>
<header><h1>Review queue</h1><span id="counter"></span></header>
<div id="progress"></div>
<div class="card" id="card"></div>
<div class="controls">
  <button class="no" onclick="decide('rejected')">Not relevant</button>
  <button class="yes" onclick="decide('approved')">Send it</button>
</div>
<p class="hint">Swipe, or use &larr;/&rarr; (or n / y). Nothing is sent from this
page — it produces the commands to record your decisions.</p>
<div id="out"></div>
<script>window.__TAU_ITEMS__ = {payload};</script>
<script>{_DECK_JS}</script>
</body></html>
"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(doc, encoding="utf-8")
    return out_path


def escape(value: str | None) -> str:
    return html.escape(value or "")
