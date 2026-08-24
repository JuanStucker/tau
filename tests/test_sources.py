"""Treatment of untrusted feed content."""

from __future__ import annotations

import json

import pytest

from tau.delivery import build_single_card
from tau.sources import FetchedItem, SourceError, fetch, normalise_text, safe_url


@pytest.mark.parametrize(
    "value",
    [
        "javascript:alert(1)",
        "JavaScript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "vbscript:msgbox",
        "file:///etc/passwd",
        "java\nscript:alert(1)",
        "  ",
        "",
        None,
        123,
    ],
)
def test_unsafe_urls_are_dropped(value):
    assert safe_url(value) is None


@pytest.mark.parametrize(
    "value",
    [
        "https://example.invalid/a",
        "http://example.invalid/a?b=c#d",
        "  https://example.invalid/trimmed  ",
    ],
)
def test_http_urls_survive(value):
    assert safe_url(value) == value.strip()


def test_card_omits_an_unsafe_url():
    match = {
        "change_summary": "s",
        "change_type": "other",
        "relevance": 50,
        "urgency": "low",
        "confidence": "high",
        "reason": "r",
        "recommended_action": None,
        "uncertain": 0,
        "model": "m",
        "prompt_version": "v",
        "project_name": "p",
        "client_name": "c",
        "source_name": "s",
        "published_at": None,
        "effective_date": None,
        "item_url": "javascript:alert(1)",
    }
    card = build_single_card(match)
    assert "actions" not in card
    assert "javascript:" not in json.dumps(card)


def test_html_is_stripped_from_feed_text():
    assert normalise_text("<p>Hello <b>world</b></p>") == "Hello world"
    assert "script" in normalise_text("<script>alert(1)</script>script")
    assert "<" not in normalise_text("<div>x</div>")


def test_entities_are_decoded():
    assert normalise_text("A &amp; B") == "A & B"


def test_hash_ignores_source_and_url():
    """Identical text from two feeds is one item."""
    a = FetchedItem(source_id="one", title="T", body="B", url="https://a.invalid")
    b = FetchedItem(source_id="two", title="T", body="B", url="https://b.invalid")
    assert a.content_hash() == b.content_hash()


def test_hash_changes_when_the_body_changes():
    a = FetchedItem(source_id="one", title="T", body="B")
    b = FetchedItem(source_id="one", title="T", body="B amended")
    assert a.content_hash() != b.content_hash()


def test_hash_ignores_insignificant_whitespace():
    a = FetchedItem(source_id="one", title="T", body="one  two")
    b = FetchedItem(source_id="one", title="T", body="one\ttwo")
    assert a.content_hash() == b.content_hash()


def test_missing_fixture_file_raises_source_error(tmp_path):
    source = {"id": "s", "kind": "fixture", "config": {"file": "absent.json"}}
    with pytest.raises(SourceError, match="fixture file not found"):
        fetch(source, timeout=1.0, fixtures_dir=tmp_path)


def test_unsupported_kind_raises_source_error(tmp_path):
    with pytest.raises(SourceError, match="unsupported source kind"):
        fetch({"id": "s", "kind": "carrier-pigeon"}, timeout=1.0, fixtures_dir=tmp_path)


def test_fixture_urls_are_sanitised(tmp_path):
    (tmp_path / "items.json").write_text(
        json.dumps(
            {"items": [{"id": "x", "title": "T", "url": "javascript:alert(1)"}]}
        ),
        encoding="utf-8",
    )
    items = fetch(
        {"id": "s", "kind": "fixture", "config": {"file": "items.json"}},
        timeout=1.0,
        fixtures_dir=tmp_path,
    )
    assert items[0].url is None
