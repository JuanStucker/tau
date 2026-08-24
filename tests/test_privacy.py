"""Data minimisation: what leaves the machine.

If any of these fail, client-identifying information is being sent to an
external AI provider. They are the tests to fix first.
"""

from __future__ import annotations

from tau.prompts import build_system_prompt, build_user_message
from tau.registry import active_projects

FORBIDDEN = [
    "Alpha Werke",
    "Beta Bank",
    "Confidential conversion programme",
    "Core banking migration",
    "E-invoicing rollout",
    "cl-one",
    "cl-two",
    "pr-conv",
    "pr-einv",
    "pr-bank",
]


def test_system_prompt_contains_no_client_identifiers(conn):
    prompt = build_system_prompt(active_projects(conn))
    for secret in FORBIDDEN:
        assert secret not in prompt, f"{secret!r} leaked into the system prompt"


def test_system_prompt_contains_the_pseudonyms_and_profile(conn):
    prompt = build_system_prompt(active_projects(conn))
    for ref in ("PRJ-901", "PRJ-902", "PRJ-903"):
        assert ref in prompt
    # The technical profile is what the model needs and is not sensitive.
    assert "SAP S/4HANA" in prompt
    assert "ViDA" in prompt


def test_owner_email_is_not_sent(conn):
    conn.execute(
        "UPDATE projects SET owner_email = ? WHERE id = 'pr-conv'",
        ("named.person@example.invalid",),
    )
    conn.commit()
    prompt = build_system_prompt(active_projects(conn))
    assert "named.person@example.invalid" not in prompt


def test_user_message_only_carries_refs(conn):
    item = {
        "title": "Some change",
        "body": "Body text",
        "source_id": "src",
        "url": "https://example.invalid/x",
    }
    message = build_user_message(item, ["PRJ-901"], max_body_chars=1000)
    for secret in FORBIDDEN:
        assert secret not in message
    assert "PRJ-901" in message


def test_catalogue_ordering_is_stable(conn):
    """An unstable prefix would silently destroy the prompt cache."""
    projects = active_projects(conn)
    first = build_system_prompt(projects)
    second = build_system_prompt(list(reversed(projects)))
    assert first == second


def test_untrusted_content_is_fenced(conn):
    item = {"title": "t", "body": "hostile text", "source_id": "s"}
    message = build_user_message(item, ["PRJ-901"], max_body_chars=1000)
    assert "UNTRUSTED CONTENT" in message
    assert "<<<END SOURCE ITEM>>>" in message
    # The body must sit inside the fence, not after it.
    assert message.index("hostile text") < message.index("<<<END SOURCE ITEM>>>")


def test_long_bodies_are_marked_as_excerpts(conn):
    item = {"title": "t", "body": "x" * 5000, "source_id": "s"}
    message = build_user_message(item, ["PRJ-901"], max_body_chars=100)
    assert "excerpt" in message
