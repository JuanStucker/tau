"""The Azure OpenAI classifier's request shape and response handling.

Runs against a mock HTTP transport, so it verifies the strict structured-output
contract, the automatic-prefix-cache ordering, usage accounting (where Azure
reports cached tokens *inside* prompt_tokens) and refusal handling — without an
Azure resource or a key.
"""

from __future__ import annotations

import json

import httpx
import openai
import pytest

from tau.llm import LLMUnavailable
from tau.llm_azure import SCHEMA_NAME, AzureOpenAIClassifier, build_response_format
from tau.providers import build_classifier, credential_env_vars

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


def _completion(
    *,
    content: str | None = None,
    refusal: str | None = None,
    finish_reason: str = "stop",
    prompt_tokens: int = 2000,
    cached_tokens: int = 1536,
    completion_tokens: int = 300,
) -> dict:
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 1,
        "model": "gpt-5-2025-08-07",
        "choices": [
            {
                "index": 0,
                "finish_reason": finish_reason,
                "message": {
                    "role": "assistant",
                    "content": content,
                    "refusal": refusal,
                },
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
            "prompt_tokens_details": {"cached_tokens": cached_tokens},
        },
    }


def _classifier(conn, settings, handler, *, max_retries: int = 0):
    client = openai.OpenAI(
        base_url="https://demo-resource.openai.azure.com/openai/v1/",
        api_key="test-key",
        max_retries=max_retries,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    return AzureOpenAIClassifier(settings, conn, client=client)


# -- the shared schema is valid under Azure's strict subset -----------------


def test_schema_satisfies_azure_strict_mode():
    fmt = build_response_format()
    assert fmt["type"] == "json_schema"
    assert fmt["json_schema"]["name"] == SCHEMA_NAME
    assert fmt["json_schema"]["strict"] is True

    unsupported = {
        "minLength", "maxLength", "pattern", "format",
        "minimum", "maximum", "multipleOf",
        "minItems", "maxItems", "uniqueItems", "contains",
        "patternProperties", "propertyNames", "minProperties", "maxProperties",
    }

    def check(node, path="root"):
        if not isinstance(node, dict):
            return
        for keyword in node:
            assert keyword not in unsupported, f"{path} uses unsupported {keyword!r}"
        if node.get("type") == "object":
            assert node.get("additionalProperties") is False, (
                f"{path} must set additionalProperties: false"
            )
            properties = node.get("properties", {})
            assert set(node.get("required", [])) == set(properties), (
                f"{path}: every property must be listed in required"
            )
            for name, child in properties.items():
                check(child, f"{path}.{name}")
        for child in node.get("anyOf", []):
            check(child, f"{path}|anyOf")
        if "items" in node:
            check(node["items"], f"{path}[]")

    check(fmt["json_schema"]["schema"])
    # The root must not itself be an anyOf.
    assert "anyOf" not in fmt["json_schema"]["schema"]


def test_cache_prefix_estimate_includes_the_schema(conn):
    """Azure prepends the schema to the system message, so it counts.

    Ignoring it understates the prefix by several hundred tokens, which is enough
    to wrongly report that caching will not happen.
    """
    pytest.importorskip("tiktoken")
    from tau.config import AZURE_CACHE_MIN_TOKENS
    from tau.llm_azure import estimate_cache_prefix_tokens, estimate_tokens
    from tau.prompts import build_system_prompt
    from tau.registry import active_projects

    system_prompt = build_system_prompt(active_projects(conn))
    system_only = estimate_tokens(system_prompt, "")
    with_schema = estimate_cache_prefix_tokens(system_prompt)

    assert with_schema > system_only + 200, "the schema must be counted"
    # Sanity-check the threshold constant is the documented one.
    assert AZURE_CACHE_MIN_TOKENS == 1024


# -- request shape ----------------------------------------------------------


def test_request_carries_the_structured_output_contract(conn, azure_settings):
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json=_completion(content=json.dumps(GOOD_PAYLOAD)))

    result = _classifier(conn, azure_settings, handler).classify("SYSTEM", "USER")
    assert result.ok, result.error
    assert result.data == GOOD_PAYLOAD

    body = json.loads(captured[0].content)
    # The deployment name goes in `model`.
    assert body["model"] == "gpt-5-relevance"
    assert body["response_format"]["json_schema"]["strict"] is True
    assert body["max_completion_tokens"] == azure_settings.max_tokens
    # Anthropic-only parameters must not leak across.
    assert "output_config" not in body
    assert "fallbacks" not in body
    assert "cache_control" not in json.dumps(body)


def test_stable_prefix_comes_before_the_volatile_item(conn, azure_settings):
    """Azure caches automatically on the prefix, so ordering is the whole lever."""
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json=_completion(content=json.dumps(GOOD_PAYLOAD)))

    _classifier(conn, azure_settings, handler).classify("CATALOGUE", "VOLATILE ITEM")
    messages = json.loads(captured[0].content)["messages"]
    assert messages[0]["role"] == "system"
    assert messages[0]["content"] == "CATALOGUE"
    assert messages[1]["role"] == "user"
    assert messages[1]["content"] == "VOLATILE ITEM"


def test_cache_retention_is_requested(conn, azure_settings):
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json=_completion(content=json.dumps(GOOD_PAYLOAD)))

    _classifier(conn, azure_settings, handler).classify("S", "U")
    assert json.loads(captured[0].content)["prompt_cache_retention"] == "in_memory"


def test_older_deployment_rejecting_new_knobs_still_works(conn, azure_settings):
    """A deployment that does not know prompt_cache_retention must not fail the run."""
    calls: list[httpx.Request] = []
    rejected = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal rejected
        calls.append(request)
        body = json.loads(request.content)
        if "prompt_cache_retention" in body and not rejected:
            rejected = True
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": "Unrecognized request argument supplied: prompt_cache_retention",
                        "type": "invalid_request_error",
                    }
                },
            )
        return httpx.Response(200, json=_completion(content=json.dumps(GOOD_PAYLOAD)))

    result = _classifier(conn, azure_settings, handler).classify("S", "U")
    assert result.ok, result.error
    assert len(calls) == 2
    assert "prompt_cache_retention" not in json.loads(calls[1].content)


# -- usage accounting -------------------------------------------------------


def test_cached_tokens_are_separated_from_prompt_tokens(conn, azure_settings):
    """Azure counts cached tokens inside prompt_tokens; costing needs them apart."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_completion(
                content=json.dumps(GOOD_PAYLOAD),
                prompt_tokens=2000,
                cached_tokens=1536,
                completion_tokens=300,
            ),
        )

    result = _classifier(conn, azure_settings, handler).classify("S", "U", run_id=None)

    row = conn.execute(
        "SELECT input_tokens, cache_read_tokens, output_tokens, cost_usd,"
        " served_by_model FROM llm_calls"
    ).fetchone()
    assert row["input_tokens"] == 464, "2000 prompt tokens minus 1536 cached"
    assert row["cache_read_tokens"] == 1536
    assert row["output_tokens"] == 300
    assert row["served_by_model"] == "gpt-5-2025-08-07"

    expected = azure_settings.cost_usd(
        input_tokens=464, output_tokens=300, cache_read_tokens=1536
    )
    assert result.cost_usd == pytest.approx(expected)
    # The cache discount must actually reduce the bill.
    assert expected < azure_settings.cost_usd(input_tokens=2000, output_tokens=300)


def test_missing_cache_details_are_handled(conn, azure_settings):
    """A deployment that omits prompt_tokens_details must not crash costing."""

    def handler(request: httpx.Request) -> httpx.Response:
        payload = _completion(content=json.dumps(GOOD_PAYLOAD))
        del payload["usage"]["prompt_tokens_details"]
        return httpx.Response(200, json=payload)

    result = _classifier(conn, azure_settings, handler).classify("S", "U")
    assert result.ok
    row = conn.execute("SELECT input_tokens, cache_read_tokens FROM llm_calls").fetchone()
    assert row["input_tokens"] == 2000
    assert row["cache_read_tokens"] == 0


# -- refusals and failure modes --------------------------------------------


def test_structured_output_refusal_is_reported(conn, azure_settings):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_completion(refusal="I can't help with that."))

    result = _classifier(conn, azure_settings, handler).classify("S", "U")
    assert result.refused is True
    assert result.data is None
    assert "declined" in (result.error or "")
    assert conn.execute("SELECT stop_reason FROM llm_calls").fetchone()[0] == "refusal"


def test_content_filter_is_treated_as_a_refusal(conn, azure_settings):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json=_completion(content=None, finish_reason="content_filter")
        )

    result = _classifier(conn, azure_settings, handler).classify("S", "U")
    assert result.refused is True
    assert "content filter" in (result.error or "")


def test_truncated_response_is_reported_not_parsed(conn, azure_settings):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_completion(content='{"change_summary": "cut off', finish_reason="length"),
        )

    result = _classifier(conn, azure_settings, handler).classify("S", "U")
    assert not result.ok
    assert "TAU_MAX_TOKENS" in (result.error or "")


def test_malformed_json_is_an_error_not_a_crash(conn, azure_settings):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_completion(content="not json"))

    result = _classifier(conn, azure_settings, handler).classify("S", "U")
    assert not result.ok
    assert "not valid JSON" in (result.error or "")


def test_bad_credential_stops_the_run(conn, azure_settings):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401, json={"error": {"message": "Access denied", "type": "invalid_request_error"}}
        )

    with pytest.raises(LLMUnavailable, match="rejected the credential"):
        _classifier(conn, azure_settings, handler).classify("S", "U")


def test_wrong_deployment_name_is_explained(conn, azure_settings):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404,
            json={"error": {"code": "DeploymentNotFound", "message": "not found"}},
        )

    with pytest.raises(LLMUnavailable, match="deployment name"):
        _classifier(conn, azure_settings, handler).classify("S", "U")


def test_rate_limit_is_retried_then_reported(conn, azure_settings):
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(429, json={"error": {"message": "too many requests"}})

    result = _classifier(conn, azure_settings, handler, max_retries=1).classify("S", "U")
    assert not result.ok
    assert len(calls) == 2


# -- construction and provider selection -----------------------------------


def test_missing_endpoint_is_explained(conn, azure_settings, monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "k")
    azure_settings.azure_endpoint = ""
    with pytest.raises(LLMUnavailable, match="AZURE_OPENAI_ENDPOINT"):
        AzureOpenAIClassifier(azure_settings, conn)


def test_missing_deployment_is_explained(conn, azure_settings, monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "k")
    azure_settings.model = ""
    with pytest.raises(LLMUnavailable, match="model deployment"):
        AzureOpenAIClassifier(azure_settings, conn)


def test_missing_key_is_explained(conn, azure_settings, monkeypatch):
    monkeypatch.delenv("AZURE_OPENAI_API_KEY", raising=False)
    with pytest.raises(LLMUnavailable, match="AZURE_OPENAI_API_KEY"):
        AzureOpenAIClassifier(azure_settings, conn)


def test_endpoint_is_normalised_into_the_v1_base_url(conn, azure_settings, monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "k")
    azure_settings.azure_endpoint = "https://demo-resource.openai.azure.com"
    classifier = AzureOpenAIClassifier(azure_settings, conn)
    assert str(classifier._client.base_url).rstrip("/").endswith("/openai/v1")


def test_provider_factory_selects_azure(conn, azure_settings, monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "k")
    assert isinstance(build_classifier(azure_settings, conn), AzureOpenAIClassifier)


def test_provider_factory_selects_anthropic(conn, settings):
    from tau.llm import AnthropicClassifier

    assert isinstance(build_classifier(settings, conn), AnthropicClassifier)


def test_offline_wins_over_the_provider(conn, azure_settings):
    from tau.stub import StubClassifier

    classifier = build_classifier(azure_settings, conn, offline=True)
    assert isinstance(classifier, StubClassifier)


def test_unusual_key_length_warns_but_does_not_block(azure_settings, monkeypatch):
    """The key format is undocumented, so length is a hint and never a verdict.

    Blocking on it would stop a valid credential from ever being tried.
    """
    from tau.providers import check_credential_shape

    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "x" * 83)
    errors, warnings = check_credential_shape(azure_settings)
    assert errors == [], "an unusual length must not be a hard error"
    assert any("83 characters" in w for w in warnings)
    assert any("not a verdict" in w for w in warnings)


@pytest.mark.parametrize("length", [32, 84])
def test_typical_key_lengths_are_silent(azure_settings, monkeypatch, length):
    from tau.providers import check_credential_shape

    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "x" * length)
    assert check_credential_shape(azure_settings) == ([], [])


def test_key_with_embedded_whitespace_is_an_error(azure_settings, monkeypatch):
    """This one is objectively broken — a key cannot contain whitespace."""
    from tau.providers import check_credential_shape

    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "x" * 40 + "\n" + "y" * 43)
    errors, _ = check_credential_shape(azure_settings)
    assert any("whitespace" in e for e in errors)


def test_credential_shape_is_not_checked_for_entra_id(azure_settings, monkeypatch):
    from tau.providers import check_credential_shape

    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "too-short")
    azure_settings.azure_use_entra_id = True
    assert check_credential_shape(azure_settings) == ([], [])


def test_credential_env_vars_per_provider(settings, azure_settings):
    assert credential_env_vars(azure_settings) == ["AZURE_OPENAI_API_KEY"]
    assert "ANTHROPIC_API_KEY" in credential_env_vars(settings)
    azure_settings.azure_use_entra_id = True
    assert credential_env_vars(azure_settings) == []
