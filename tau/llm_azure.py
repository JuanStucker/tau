"""Azure OpenAI classifier.

Implements the same ``Classifier`` protocol as the Anthropic client, so the
pipeline is unchanged by the provider swap. Four things differ in substance
rather than syntax, and each is handled here:

* **Prompt caching is automatic.** There is no ``cache_control`` breakpoint to
  place — Azure hashes the prompt prefix and reuses it. The architecture still
  matters (stable catalogue first, volatile article last), but it only pays off
  if the prefix reaches ``AZURE_CACHE_MIN_TOKENS``; below that nothing caches,
  however stable it is. ``tau doctor`` checks this.
* **Usage is reported differently.** ``prompt_tokens`` is the *total* input
  including cached tokens, so the uncached count has to be derived before
  costing. Anthropic reports the two separately.
* **Refusals are a message field**, not a stop reason, and there is no
  server-side fallback parameter.
* **Deployment, not model.** The ``model`` argument carries the Azure deployment
  name.
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

from .config import Settings
from .db import utcnow
from .llm import Assessment, LLMUnavailable
from .prompts import CLASSIFIER_SCHEMA, PROMPT_VERSION

SCHEMA_NAME = "project_relevance_assessment"

# Retention values Azure accepts on the request.
CACHE_RETENTIONS = {"in_memory", "24h"}


def _encoding() -> Any:
    try:
        import tiktoken
    except ImportError as exc:
        raise LLMUnavailable(
            "estimating tokens without an API call needs 'tiktoken'. "
            "Run: uv sync --extra tokens"
        ) from exc
    # Deployment names are arbitrary, so a model-specific encoding cannot be
    # resolved from them. o200k_base covers the current GPT-4o/5 families.
    return tiktoken.get_encoding("o200k_base")


def estimate_tokens(system_prompt: str, user_message: str) -> int:
    """Estimate the input token count locally.

    Azure has no token-counting endpoint, so this is a local estimate rather than
    an authoritative count — which is why it needs no credentials and can run in
    ``tau doctor`` before anything is configured.
    """
    encoding = _encoding()
    return len(encoding.encode(system_prompt)) + len(encoding.encode(user_message))


def estimate_cache_prefix_tokens(system_prompt: str) -> int:
    """Estimate the prefix Azure hashes for its automatic prompt cache.

    Azure prepends the structured-output schema to the system message, so the
    schema counts toward the caching minimum. Measuring the system prompt alone
    understates the prefix by the size of the schema — here, several hundred
    tokens — which is enough to flip the answer to "will not cache".
    """
    encoding = _encoding()
    schema = json.dumps(build_response_format()["json_schema"], sort_keys=True)
    return len(encoding.encode(schema)) + len(encoding.encode(system_prompt))


def build_response_format() -> dict[str, Any]:
    """The strict structured-output contract.

    ``CLASSIFIER_SCHEMA`` is shared with the Anthropic client unchanged: it
    already satisfies Azure's strict subset (``additionalProperties: false`` on
    every object, every property listed in ``required``, nullables via ``anyOf``,
    and none of the unsupported keywords such as ``minLength`` or ``minItems``).
    """
    return {
        "type": "json_schema",
        "json_schema": {
            "name": SCHEMA_NAME,
            "strict": True,
            "schema": CLASSIFIER_SCHEMA,
        },
    }


class AzureOpenAIClassifier:
    def __init__(
        self,
        settings: Settings,
        conn: sqlite3.Connection,
        *,
        client: Any | None = None,
    ) -> None:
        self.settings = settings
        self.conn = conn
        try:
            import openai
        except ImportError as exc:  # pragma: no cover - dependency guard
            raise LLMUnavailable(
                "the 'openai' package is not installed; run 'uv sync'"
            ) from exc
        self._openai = openai

        if client is not None:
            self._client = client
            return

        if not settings.azure_endpoint:
            raise LLMUnavailable(
                "AZURE_OPENAI_ENDPOINT is not set. It should be the resource "
                "endpoint, e.g. https://my-resource.openai.azure.com"
            )
        if not settings.model:
            raise LLMUnavailable(
                "TAU_MODEL is not set. On Azure this must be the name of your "
                "model deployment, not a model id."
            )

        # The v1 surface: a plain OpenAI client pointed at the resource's
        # /openai/v1/ path. No api_version juggling.
        base_url = f"{settings.azure_endpoint}/openai/v1/"
        if settings.azure_use_entra_id:
            api_key = self._entra_token_provider()
        else:
            import os

            api_key = os.environ.get("AZURE_OPENAI_API_KEY", "")
            if not api_key:
                raise LLMUnavailable(
                    "AZURE_OPENAI_API_KEY is not set. Set it, or set "
                    "TAU_AZURE_USE_ENTRA_ID=1 to authenticate with Entra ID."
                )
        self._client = openai.OpenAI(
            base_url=base_url, api_key=api_key, max_retries=3
        )

    @staticmethod
    def _entra_token_provider() -> Any:
        try:
            from azure.identity import DefaultAzureCredential, get_bearer_token_provider
        except ImportError as exc:
            raise LLMUnavailable(
                "TAU_AZURE_USE_ENTRA_ID is set but 'azure-identity' is not "
                "installed. Run: uv sync --extra entra"
            ) from exc
        return get_bearer_token_provider(
            DefaultAzureCredential(), "https://ai.azure.com/.default"
        )

    # -- public API ---------------------------------------------------------

    def count_tokens(self, system_prompt: str, user_message: str) -> int:
        return estimate_tokens(system_prompt, user_message)

    def classify(
        self, system_prompt: str, user_message: str, *, run_id: int | None = None
    ) -> Assessment:
        started = time.monotonic()
        try:
            response = self._create(system_prompt, user_message)
        except self._openai.APIStatusError as exc:
            latency = int((time.monotonic() - started) * 1000)
            self._record(run_id, latency_ms=latency, error=f"{type(exc).__name__}: {exc}")
            if isinstance(exc, self._openai.AuthenticationError):
                raise LLMUnavailable(
                    "Azure OpenAI rejected the credential (401).\n"
                    f"  endpoint: {self.settings.azure_endpoint}\n"
                    "This message is the same whatever the key is, so it does not\n"
                    "tell you which of these it is. Check in order:\n"
                    "  1. Is the key from THIS resource? In the portal, open the\n"
                    "     resource whose endpoint is above, then Keys and Endpoint,\n"
                    "     and use its KEY 1. A key copied from a different resource\n"
                    "     or an AI Foundry project gives exactly this error.\n"
                    "  2. Is key authentication disabled? Many tenants set\n"
                    "     disableLocalAuth on Cognitive Services accounts by policy.\n"
                    "     Keys still appear in the portal but always return 401.\n"
                    "     Then the fix is Entra ID: uv sync --extra entra, az login,\n"
                    "     and set TAU_AZURE_USE_ENTRA_ID=1.\n"
                    "  3. Was the key regenerated after you copied it?\n"
                    f"  ({exc})"
                ) from exc
            if isinstance(exc, self._openai.NotFoundError):
                raise LLMUnavailable(
                    f"deployment {self.settings.model!r} was not found at "
                    f"{self.settings.azure_endpoint} — check TAU_MODEL is the "
                    f"deployment name. ({exc})"
                ) from exc
            return Assessment(None, error=f"{type(exc).__name__}: {exc}")
        except self._openai.APIConnectionError as exc:
            latency = int((time.monotonic() - started) * 1000)
            self._record(run_id, latency_ms=latency, error=f"connection error: {exc}")
            return Assessment(None, error=f"connection error: {exc}")

        latency_ms = int((time.monotonic() - started) * 1000)
        usage = self._usage(response)
        cost = self.settings.cost_usd(
            input_tokens=usage["uncached_input"],
            output_tokens=usage["output"],
            cache_read_tokens=usage["cached"],
        )
        served_by = getattr(response, "model", None)

        choice = response.choices[0] if response.choices else None
        message = getattr(choice, "message", None)

        # A structured-output refusal arrives as a populated `refusal` field with
        # no content. Check it before reading content.
        refusal = getattr(message, "refusal", None) if message else None
        if refusal:
            self._record(
                run_id,
                latency_ms=latency_ms,
                usage=usage,
                cost=cost,
                stop_reason="refusal",
                served_by_model=served_by,
                error=f"model declined: {refusal}",
            )
            return Assessment(
                None,
                refused=True,
                stop_reason="refusal",
                served_by_model=served_by,
                cost_usd=cost,
                error=f"model declined: {refusal}",
            )

        finish_reason = getattr(choice, "finish_reason", None) if choice else None
        if finish_reason == "content_filter":
            self._record(
                run_id,
                latency_ms=latency_ms,
                usage=usage,
                cost=cost,
                stop_reason="content_filter",
                served_by_model=served_by,
                error="blocked by the Azure content filter",
            )
            return Assessment(
                None,
                refused=True,
                stop_reason="content_filter",
                served_by_model=served_by,
                cost_usd=cost,
                error="blocked by the Azure content filter",
            )

        text = getattr(message, "content", None) if message else None
        if not text:
            self._record(
                run_id,
                latency_ms=latency_ms,
                usage=usage,
                cost=cost,
                stop_reason=finish_reason,
                served_by_model=served_by,
                error="response contained no content",
            )
            return Assessment(
                None,
                stop_reason=finish_reason,
                cost_usd=cost,
                error="response contained no content",
            )
        if finish_reason == "length":
            # Truncated JSON is not worth parsing; say so plainly.
            self._record(
                run_id,
                latency_ms=latency_ms,
                usage=usage,
                cost=cost,
                stop_reason="length",
                served_by_model=served_by,
                error="response hit max_tokens and was truncated",
            )
            return Assessment(
                None,
                stop_reason="length",
                cost_usd=cost,
                error=(
                    "response hit max_tokens and was truncated; raise "
                    "TAU_MAX_TOKENS"
                ),
            )

        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            self._record(
                run_id,
                latency_ms=latency_ms,
                usage=usage,
                cost=cost,
                stop_reason=finish_reason,
                served_by_model=served_by,
                error=f"response was not valid JSON: {exc}",
            )
            return Assessment(
                None,
                stop_reason=finish_reason,
                cost_usd=cost,
                error=f"response was not valid JSON: {exc}",
            )

        self._record(
            run_id,
            latency_ms=latency_ms,
            usage=usage,
            cost=cost,
            stop_reason=finish_reason,
            served_by_model=served_by,
        )
        return Assessment(
            data,
            stop_reason=finish_reason,
            served_by_model=served_by,
            cost_usd=cost,
        )

    # -- internals ----------------------------------------------------------

    def _create(self, system_prompt: str, user_message: str) -> Any:
        kwargs: dict[str, Any] = {
            "model": self.settings.model,
            "max_completion_tokens": self.settings.max_tokens,
            # Stable prefix first so the automatic prefix cache can match it;
            # the volatile source item goes last.
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_message},
            ],
            "response_format": build_response_format(),
        }
        retention = self.settings.azure_cache_retention
        if retention in CACHE_RETENTIONS:
            kwargs["prompt_cache_retention"] = retention
        try:
            return self._client.chat.completions.create(**kwargs)
        except self._openai.BadRequestError as exc:
            # Older deployments reject the newer knobs. Retry without them once
            # rather than failing the whole run.
            message = str(exc).lower()
            for unsupported in ("prompt_cache_retention", "max_completion_tokens"):
                if unsupported in message and unsupported in kwargs:
                    kwargs.pop(unsupported)
                    if unsupported == "max_completion_tokens":
                        kwargs["max_tokens"] = self.settings.max_tokens
                    return self._client.chat.completions.create(**kwargs)
            raise

    @staticmethod
    def _usage(response: Any) -> dict[str, int]:
        usage = getattr(response, "usage", None)
        prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0) if usage else 0
        output = int(getattr(usage, "completion_tokens", 0) or 0) if usage else 0
        details = getattr(usage, "prompt_tokens_details", None) if usage else None
        cached = int(getattr(details, "cached_tokens", 0) or 0) if details else 0
        return {
            "prompt": prompt_tokens,
            "cached": cached,
            # Azure includes cached tokens in prompt_tokens; the cost model wants
            # them separated. max() guards against a provider-side inconsistency.
            "uncached_input": max(0, prompt_tokens - cached),
            "output": output,
        }

    def _record(
        self,
        run_id: int | None,
        *,
        latency_ms: int,
        usage: dict[str, int] | None = None,
        cost: float = 0.0,
        stop_reason: str | None = None,
        served_by_model: str | None = None,
        error: str | None = None,
    ) -> None:
        usage = usage or {"uncached_input": 0, "cached": 0, "output": 0}
        self.conn.execute(
            "INSERT INTO llm_calls (run_id, purpose, model, served_by_model,"
            " prompt_version, input_tokens, output_tokens, cache_read_tokens,"
            " cache_write_tokens, cost_usd, latency_ms, stop_reason, error, created_at)"
            " VALUES (?, 'relevance', ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)",
            (
                run_id,
                self.settings.model,
                served_by_model,
                PROMPT_VERSION,
                usage["uncached_input"],
                usage["output"],
                usage["cached"],
                cost,
                latency_ms,
                stop_reason,
                error,
                utcnow(),
            ),
        )
        self.conn.commit()
