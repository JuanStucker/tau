"""Source adapters.

Every adapter returns a list of :class:`FetchedItem`. All text coming out of a
source is untrusted third-party content: it is stored and rendered as data, and
it is fenced when handed to the model (see ``tau.llm.prompts``).
"""

from __future__ import annotations

import hashlib
import html
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"[ \t\r\f\v]+")


@dataclass
class FetchedItem:
    source_id: str
    title: str
    url: str | None = None
    external_id: str | None = None
    summary: str | None = None
    body: str | None = None
    published_at: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)
    body_truncated: bool = False

    def content_hash(self) -> str:
        """Stable identity for change detection and deduplication.

        Deliberately excludes ``source_id`` and the item URL: the same
        announcement syndicated through two approved feeds hashes identically
        and is therefore ingested — and notified — once. Includes the body so an
        edited or amended article is treated as a new version rather than a
        duplicate.
        """
        payload = "␟".join(
            [
                normalise_text(self.title),
                normalise_text(self.summary or ""),
                normalise_text(self.body or ""),
            ]
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class SourceError(RuntimeError):
    """Raised when a source cannot be fetched; recorded, never fatal."""


def strip_html(value: str) -> str:
    return html.unescape(_TAG_RE.sub(" ", value))


def normalise_text(value: str) -> str:
    text = strip_html(value)
    text = _WS_RE.sub(" ", text)
    lines = [line.strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def safe_url(value: Any) -> str | None:
    """Accept only http(s) URLs from a feed.

    Item URLs end up in a clickable Teams card action and in the reviewer's HTML
    deck. A feed is untrusted input, so a ``javascript:`` or ``data:`` URL would
    otherwise become a click target for a reviewer. Anything that is not plain
    http(s) is dropped rather than rendered.
    """
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not candidate:
        return None
    scheme = candidate.split(":", 1)[0].lower() if ":" in candidate else ""
    if scheme not in {"http", "https"}:
        return None
    # Control characters can be used to smuggle a scheme past naive checks.
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in candidate):
        return None
    return candidate


def _to_iso(value: Any) -> str | None:
    if not value:
        return None
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).isoformat(
                timespec="seconds"
            )
        except ValueError:
            return value
    if isinstance(value, (tuple, list)) and len(value) >= 6:
        try:
            return datetime(*value[:6], tzinfo=timezone.utc).isoformat(
                timespec="seconds"
            )
        except (TypeError, ValueError):
            return None
    return None


def fetch_rss(source: dict[str, Any], *, timeout: float) -> list[FetchedItem]:
    import feedparser

    url = source["url"]
    try:
        response = httpx.get(
            url,
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": "tau/0.1 (+internal monitoring)"},
        )
        response.raise_for_status()
    except httpx.HTTPError as exc:
        raise SourceError(f"HTTP error fetching {url}: {exc}") from exc

    parsed = feedparser.parse(response.content)
    if parsed.bozo and not parsed.entries:
        raise SourceError(f"feed at {url} could not be parsed: {parsed.bozo_exception}")

    items: list[FetchedItem] = []
    for entry in parsed.entries:
        summary = normalise_text(entry.get("summary", "") or "")
        body_parts = [
            normalise_text(content.get("value", ""))
            for content in entry.get("content", []) or []
        ]
        body = "\n\n".join(part for part in body_parts if part) or summary
        items.append(
            FetchedItem(
                source_id=source["id"],
                title=normalise_text(entry.get("title", "") or "(untitled)"),
                url=safe_url(entry.get("link")),
                external_id=entry.get("id") or entry.get("guid") or entry.get("link"),
                summary=summary or None,
                body=body or None,
                published_at=_to_iso(
                    entry.get("published_parsed") or entry.get("updated_parsed")
                ),
                raw={"source_kind": "rss", "feed_title": parsed.feed.get("title")},
            )
        )
    return items


def fetch_fixture(
    source: dict[str, Any], *, fixtures_dir: Path
) -> list[FetchedItem]:
    """Read items from a local JSON file.

    Used for the offline demo and for tests: the pipeline is identical, only the
    transport differs.
    """
    filename = source["config"].get("file")
    if not filename:
        raise SourceError(f"fixture source {source['id']} has no config.file")
    path = fixtures_dir / filename
    if not path.exists():
        raise SourceError(f"fixture file not found: {path}")

    with path.open("r", encoding="utf-8") as fh:
        payload = json.load(fh)

    items = []
    for entry in payload.get("items", []):
        items.append(
            FetchedItem(
                source_id=source["id"],
                title=normalise_text(entry.get("title", "(untitled)")),
                url=safe_url(entry.get("url")),
                external_id=entry.get("id") or entry.get("url"),
                summary=normalise_text(entry.get("summary", "")) or None,
                body=normalise_text(entry.get("body", "")) or None,
                published_at=_to_iso(entry.get("published_at")),
                raw={"source_kind": "fixture"},
            )
        )
    return items


def fetch(
    source: dict[str, Any], *, timeout: float, fixtures_dir: Path
) -> list[FetchedItem]:
    kind = source["kind"]
    if kind in {"rss", "atom"}:
        return fetch_rss(source, timeout=timeout)
    if kind == "fixture":
        return fetch_fixture(source, fixtures_dir=fixtures_dir)
    raise SourceError(f"unsupported source kind: {kind}")
