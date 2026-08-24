"""What the classifier actually puts on the wire, and how it reads responses back.

These run against a mock HTTP transport rather than the live API, so they verify
the request shape (structured output, effort, prompt-cache breakpoint, refusal
fallback) and the response handling (usage accounting, refusals, malformed
output) without a key or a network call.
"""

from __future__ import annotations

import json

import anthropic
import httpx
import pytest

from tau.llm import REFUSAL_FALLBACK_BETA, AnthropicClassifier

GOOD_PAYLOAD = {
    "change_summary": "A rule changed",
    "change_type": "regulatory",
    "effective_date": "2030-07-01",
    "assessments": [
        {
            "project_ref": "PRJ-901",
            "relevant": True,
            "relevance": 80,
            "urgency": "medium",
            "confidence": "high",
            "uncertain": False,
            "reason": "names FI",
            "recommended_action": "Review the configuration.",
        }
    ],
}


def _response_body(
    *,
    text: str | None = None,
    stop_reason: str = "end_turn",
    model: str = "claude-opus-5",
) -> dict:
    content = []
    # Thinking is on by default on Opus 5, and its text is omitted — the parser
    # must skip past this block to find the JSON.
    content.append({"type": "thinking", "thinking": "", "signature": "sig"})
    if text is not None:
        content.append({"type": "text", "text": text})
    body = {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {
            "input_tokens": 120,
            "output_tokens": 240,
            "cache_creation_input_tokens": 900,
            "cache_read_input_tokens": 1500,
        },
    }
    if stop_reason == "refusal":
        body["stop_details"] = {
            "type": "refusal",
            "category": "cyber",
            "explanation": "declined",
        }
    return body


def _classifier(conn, settings, handler, *, max_retries: int = 0):
    client = anthropic.Anthropic(
        api_key="sk-ant-test",
        max_retries=max_retries,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    return AnthropicClassifier(settings, conn, client=client)


def test_request_carries_the_structured_output_contract(conn, settings):
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json=_response_body(text=json.dumps(GOOD_PAYLOAD)))

    result = _classifier(conn, settings, handler).classify("SYSTEM", "USER")
    assert result.ok
    assert result.data == GOOD_PAYLOAD

    body = json.loads(captured[0].content)
    assert body["model"] == settings.model
    fmt = body["output_config"]["format"]
    assert fmt["type"] == "json_schema"
    assert fmt["schema"]["required"] == [
        "change_summary",
        "change_type",
        "effective_date",
        "assessments",
    ]
    assert fmt["schema"]["additionalProperties"] is False
    assert body["output_config"]["effort"] == settings.effort
    # No sampling parameters or budget_tokens — both are rejected on Opus 5.
    assert "temperature" not in body
    assert "top_p" not in body
    assert "thinking" not in body


def test_cache_breakpoint_sits_on_the_system_prefix(conn, settings):
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json=_response_body(text=json.dumps(GOOD_PAYLOAD)))

    _classifier(conn, settings, handler).classify("SYSTEM PREFIX", "VOLATILE ITEM")
    body = json.loads(captured[0].content)

    assert body["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert body["system"][0]["text"] == "SYSTEM PREFIX"
    # The volatile part must be after the breakpoint, i.e. in the user turn.
    assert body["messages"][0]["content"] == "VOLATILE ITEM"
    assert "VOLATILE ITEM" not in json.dumps(body["system"])


def test_refusal_fallback_is_requested_by_default(conn, settings):
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json=_response_body(text=json.dumps(GOOD_PAYLOAD)))

    _classifier(conn, settings, handler).classify("S", "U")
    body = json.loads(captured[0].content)
    assert body["fallbacks"] == "default"
    assert REFUSAL_FALLBACK_BETA in captured[0].headers["anthropic-beta"]


def test_usage_is_costed_across_cache_tiers(conn, settings):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_response_body(text=json.dumps(GOOD_PAYLOAD)))

    result = _classifier(conn, settings, handler).classify("S", "U", run_id=None)
    expected = settings.cost_usd(
        input_tokens=120,
        output_tokens=240,
        cache_read_tokens=1500,
        cache_write_tokens=900,
    )
    assert result.cost_usd == pytest.approx(expected)

    row = conn.execute(
        "SELECT input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,"
        " cost_usd, served_by_model FROM llm_calls"
    ).fetchone()
    assert row["input_tokens"] == 120
    assert row["cache_read_tokens"] == 1500
    assert row["cache_write_tokens"] == 900
    assert row["cost_usd"] == pytest.approx(expected)
    assert row["served_by_model"] == "claude-opus-5"


def test_refusal_is_reported_without_touching_content(conn, settings):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_response_body(stop_reason="refusal"))

    result = _classifier(conn, settings, handler).classify("S", "U")
    assert result.refused is True
    assert result.data is None
    assert "cyber" in (result.error or "")
    row = conn.execute("SELECT stop_reason, error FROM llm_calls").fetchone()
    assert row["stop_reason"] == "refusal"


def test_fallback_served_response_is_attributed(conn, settings):
    """When a fallback model answers, the match records that model."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_response_body(
                text=json.dumps(GOOD_PAYLOAD), model="claude-opus-4-8"
            ),
        )

    result = _classifier(conn, settings, handler).classify("S", "U")
    assert result.served_by_model == "claude-opus-4-8"


def test_missing_fallback_beta_degrades_and_retries(conn, settings):
    """An account without the beta must still get an assessment."""
    calls: list[httpx.Request] = []
    rejected_once = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal rejected_once
        calls.append(request)
        if not rejected_once:
            rejected_once = True
            return httpx.Response(
                400,
                json={
                    "type": "error",
                    "error": {
                        "type": "invalid_request_error",
                        "message": "fallbacks is not available for this account",
                    },
                },
            )
        return httpx.Response(200, json=_response_body(text=json.dumps(GOOD_PAYLOAD)))

    classifier = _classifier(conn, settings, handler)
    result = classifier.classify("S", "U")
    assert result.ok, result.error
    assert len(calls) == 2, "should have retried once without the beta"
    assert "fallbacks" not in json.loads(calls[1].content)

    # And it does not ask for the beta again on subsequent calls.
    before = len(calls)
    assert classifier.classify("S", "U").ok
    assert len(calls) == before + 1
    assert "fallbacks" not in json.loads(calls[-1].content)


def test_unrelated_bad_request_is_not_swallowed(conn, settings):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "type": "error",
                "error": {
                    "type": "invalid_request_error",
                    "message": "max_tokens: must be greater than 0",
                },
            },
        )

    result = _classifier(conn, settings, handler).classify("S", "U")
    assert not result.ok
    assert "max_tokens" in (result.error or "")


def test_malformed_json_is_an_error_not_a_crash(conn, settings):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_response_body(text="not json at all"))

    result = _classifier(conn, settings, handler).classify("S", "U")
    assert not result.ok
    assert "not valid JSON" in (result.error or "")


def test_empty_content_is_an_error_not_a_crash(conn, settings):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_response_body(text=None))

    result = _classifier(conn, settings, handler).classify("S", "U")
    assert not result.ok
    assert "no text block" in (result.error or "")


def test_authentication_failure_stops_the_run(conn, settings):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            json={
                "type": "error",
                "error": {"type": "authentication_error", "message": "invalid x-api-key"},
            },
        )

    from tau.llm import LLMUnavailable

    with pytest.raises(LLMUnavailable):
        _classifier(conn, settings, handler).classify("S", "U")


def test_server_errors_are_retried_then_reported(conn, settings):
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            529, json={"type": "error", "error": {"type": "overloaded_error", "message": "busy"}}
        )

    settings.use_refusal_fallback = False
    result = _classifier(conn, settings, handler, max_retries=1).classify("S", "U")
    assert not result.ok
    # The SDK retries transient failures: one initial attempt plus one retry.
    assert len(calls) == 2
    assert "overloaded" in (result.error or "").lower()


def test_count_tokens_hits_the_counting_endpoint(conn, settings):
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"input_tokens": 4321})

    tokens = _classifier(conn, settings, handler).count_tokens("SYSTEM", "USER")
    assert tokens == 4321
    assert captured[0].url.path.endswith("/count_tokens")
