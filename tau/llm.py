"""Anthropic API client wrapper.

Responsibilities beyond the raw call:

* prompt caching on the stable system prefix (instructions + project catalogue);
* per-call usage and cost accounting written to ``llm_calls``;
* refusal handling — a declined request is a reviewable outcome, not a crash;
* server-side refusal fallbacks, degrading gracefully if the beta is not
  enabled for the account.
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any, Protocol

from .config import Settings
from .db import utcnow
from .prompts import CLASSIFIER_SCHEMA, PROMPT_VERSION

REFUSAL_FALLBACK_BETA = "server-side-fallback-2026-07-01"


class LLMUnavailable(RuntimeError):
    """The model could not be reached at all (auth, network, quota)."""


class Classifier(Protocol):
    """Interface the pipeline depends on, so tests can substitute a fake."""

    def classify(
        self, system_prompt: str, user_message: str, *, run_id: int | None = None
    ) -> "Assessment": ...


class Assessment:
    """Outcome of one classification call."""

    def __init__(
        self,
        data: dict[str, Any] | None,
        *,
        refused: bool = False,
        stop_reason: str | None = None,
        served_by_model: str | None = None,
        cost_usd: float = 0.0,
        error: str | None = None,
    ) -> None:
        self.data = data
        self.refused = refused
        self.stop_reason = stop_reason
        self.served_by_model = served_by_model
        self.cost_usd = cost_usd
        self.error = error

    @property
    def ok(self) -> bool:
        return self.data is not None


class AnthropicClassifier:
    def __init__(
        self,
        settings: Settings,
        conn: sqlite3.Connection,
        *,
        client: Any | None = None,
    ) -> None:
        self.settings = settings
        self.conn = conn
        self._fallback_enabled = settings.use_refusal_fallback
        try:
            import anthropic
        except ImportError as exc:  # pragma: no cover - dependency guard
            raise LLMUnavailable(
                "the 'anthropic' package is not installed; run 'uv sync'"
            ) from exc
        self._anthropic = anthropic
        # The SDK already retries 429/5xx with backoff; give it one extra try.
        # `client` is injectable so tests can assert on the wire format.
        self._client = client or anthropic.Anthropic(max_retries=3)

    # -- public API ---------------------------------------------------------

    def count_tokens(self, system_prompt: str, user_message: str) -> int:
        result = self._client.messages.count_tokens(
            model=self.settings.model,
            system=[{"type": "text", "text": system_prompt}],
            messages=[{"role": "user", "content": user_message}],
        )
        return int(result.input_tokens)

    def classify(
        self, system_prompt: str, user_message: str, *, run_id: int | None = None
    ) -> Assessment:
        started = time.monotonic()
        try:
            response = self._create(system_prompt, user_message)
        except TypeError as exc:
            # The SDK resolves credentials lazily and raises TypeError at request
            # time when it finds none. Report that as a missing key rather than
            # letting a bare TypeError reach the user.
            if "authentication" not in str(exc).lower():
                raise
            raise LLMUnavailable(
                "no API credentials found. Set the provider API key in the "
                "environment, or use 'tau run --offline' to run without a model."
            ) from exc
        except self._anthropic.APIStatusError as exc:
            self._record(
                run_id,
                latency_ms=int((time.monotonic() - started) * 1000),
                error=f"{type(exc).__name__}: {exc}",
            )
            if isinstance(exc, self._anthropic.AuthenticationError):
                raise LLMUnavailable(f"authentication failed: {exc}") from exc
            return Assessment(None, error=f"{type(exc).__name__}: {exc}")
        except self._anthropic.APIConnectionError as exc:
            self._record(
                run_id,
                latency_ms=int((time.monotonic() - started) * 1000),
                error=f"connection error: {exc}",
            )
            return Assessment(None, error=f"connection error: {exc}")

        latency_ms = int((time.monotonic() - started) * 1000)
        usage = response.usage
        cost = self.settings.cost_usd(
            input_tokens=getattr(usage, "input_tokens", 0) or 0,
            output_tokens=getattr(usage, "output_tokens", 0) or 0,
            cache_read_tokens=getattr(usage, "cache_read_input_tokens", 0) or 0,
            cache_write_tokens=getattr(usage, "cache_creation_input_tokens", 0) or 0,
        )
        served_by = getattr(response, "model", None)

        # A refusal arrives as a successful response with an empty or partial
        # body. Check it before touching content.
        if response.stop_reason == "refusal":
            details = getattr(response, "stop_details", None)
            category = getattr(details, "category", None) if details else None
            self._record(
                run_id,
                latency_ms=latency_ms,
                usage=usage,
                cost=cost,
                stop_reason="refusal",
                served_by_model=served_by,
                error=f"declined by safety classifier (category={category})",
            )
            return Assessment(
                None,
                refused=True,
                stop_reason="refusal",
                served_by_model=served_by,
                cost_usd=cost,
                error=f"declined by safety classifier (category={category})",
            )

        text = next(
            (block.text for block in response.content if block.type == "text"), None
        )
        if not text:
            self._record(
                run_id,
                latency_ms=latency_ms,
                usage=usage,
                cost=cost,
                stop_reason=response.stop_reason,
                served_by_model=served_by,
                error="response contained no text block",
            )
            return Assessment(
                None,
                stop_reason=response.stop_reason,
                cost_usd=cost,
                error="response contained no text block",
            )

        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            self._record(
                run_id,
                latency_ms=latency_ms,
                usage=usage,
                cost=cost,
                stop_reason=response.stop_reason,
                served_by_model=served_by,
                error=f"response was not valid JSON: {exc}",
            )
            return Assessment(
                None,
                stop_reason=response.stop_reason,
                cost_usd=cost,
                error=f"response was not valid JSON: {exc}",
            )

        self._record(
            run_id,
            latency_ms=latency_ms,
            usage=usage,
            cost=cost,
            stop_reason=response.stop_reason,
            served_by_model=served_by,
        )
        return Assessment(
            data,
            stop_reason=response.stop_reason,
            served_by_model=served_by,
            cost_usd=cost,
        )

    # -- internals ----------------------------------------------------------

    def _request_kwargs(self, system_prompt: str, user_message: str) -> dict[str, Any]:
        return {
            "model": self.settings.model,
            "max_tokens": self.settings.max_tokens,
            # cache_control on the last system block caches the instructions and
            # the project catalogue together; the volatile item is in the user
            # turn, after the breakpoint.
            "system": [
                {
                    "type": "text",
                    "text": system_prompt,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            "messages": [{"role": "user", "content": user_message}],
            "output_config": {
                "effort": self.settings.effort,
                "format": {"type": "json_schema", "schema": CLASSIFIER_SCHEMA},
            },
        }

    def _create(self, system_prompt: str, user_message: str) -> Any:
        kwargs = self._request_kwargs(system_prompt, user_message)
        if not self._fallback_enabled:
            return self._client.messages.create(**kwargs)

        try:
            return self._client.beta.messages.create(
                **kwargs, betas=[REFUSAL_FALLBACK_BETA], fallbacks="default"
            )
        except self._anthropic.BadRequestError as exc:
            message = str(exc).lower()
            if "fallback" not in message and "beta" not in message:
                raise
            # The account does not have the fallback beta. Stop asking for it and
            # continue without; refusals then surface for manual review.
            self._fallback_enabled = False
            return self._client.messages.create(**kwargs)

    def _record(
        self,
        run_id: int | None,
        *,
        latency_ms: int,
        usage: Any | None = None,
        cost: float = 0.0,
        stop_reason: str | None = None,
        served_by_model: str | None = None,
        error: str | None = None,
    ) -> None:
        self.conn.execute(
            "INSERT INTO llm_calls (run_id, purpose, model, served_by_model,"
            " prompt_version, input_tokens, output_tokens, cache_read_tokens,"
            " cache_write_tokens, cost_usd, latency_ms, stop_reason, error, created_at)"
            " VALUES (?, 'relevance', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                self.settings.model,
                served_by_model,
                PROMPT_VERSION,
                getattr(usage, "input_tokens", 0) or 0 if usage else 0,
                getattr(usage, "output_tokens", 0) or 0 if usage else 0,
                getattr(usage, "cache_read_input_tokens", 0) or 0 if usage else 0,
                getattr(usage, "cache_creation_input_tokens", 0) or 0 if usage else 0,
                cost,
                latency_ms,
                stop_reason,
                error,
                utcnow(),
            ),
        )
        self.conn.commit()
