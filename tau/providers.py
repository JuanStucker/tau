"""Provider selection.

The pipeline depends only on the ``Classifier`` protocol, so choosing a provider
is a single lookup rather than a branch anywhere in the matching logic.
"""

from __future__ import annotations

import sqlite3

from .config import Settings
from .llm import Classifier, LLMUnavailable


def build_classifier(
    settings: Settings, conn: sqlite3.Connection, *, offline: bool = False
) -> Classifier:
    if offline:
        from .registry import active_projects, topics_by_id
        from .stub import StubClassifier

        return StubClassifier(active_projects(conn), topics_by_id(conn))

    if settings.provider == "azure_openai":
        from .llm_azure import AzureOpenAIClassifier

        return AzureOpenAIClassifier(settings, conn)

    if settings.provider == "anthropic":
        from .llm import AnthropicClassifier

        return AnthropicClassifier(settings, conn)

    raise LLMUnavailable(f"unknown provider: {settings.provider!r}")


def credential_env_vars(settings: Settings) -> list[str]:
    """Which environment variables carry this provider's credential."""
    if settings.provider == "azure_openai":
        if settings.azure_use_entra_id:
            return []  # Entra ID comes from the ambient Azure credential chain.
        return ["AZURE_OPENAI_API_KEY"]
    return ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"]


# Lengths commonly seen from the portal: 32 for classic Cognitive Services keys,
# 84 for AI Foundry keys. Microsoft does not document the key format, so this is
# observation rather than specification — it may inform a warning, never a block.
AZURE_KEY_TYPICAL_LENGTHS = (32, 84)


def check_credential_shape(settings: Settings) -> tuple[list[str], list[str]]:
    """Inspect the credential locally. Returns (errors, warnings).

    Only objectively broken values are errors — a key cannot contain whitespace.
    An unusual *length* is merely suspicious: the key format is undocumented, so
    the service is the authority on validity and a length check must never stop a
    request from being made.
    """
    import os

    errors: list[str] = []
    warnings: list[str] = []
    if settings.provider != "azure_openai" or settings.azure_use_entra_id:
        return errors, warnings

    key = os.environ.get("AZURE_OPENAI_API_KEY", "")
    if not key:
        return errors, warnings
    if any(ch.isspace() for ch in key):
        errors.append(
            "AZURE_OPENAI_API_KEY contains whitespace — a key is a single "
            "unbroken string, so this one is malformed. If it was pasted across "
            "a line break, re-copy it onto one line."
        )
    if len(key) not in AZURE_KEY_TYPICAL_LENGTHS:
        warnings.append(
            f"AZURE_OPENAI_API_KEY is {len(key)} characters. Portal keys are "
            f"usually {' or '.join(str(n) for n in AZURE_KEY_TYPICAL_LENGTHS)}, "
            "so this may have been truncated — but the format is undocumented, "
            "so this is a hint, not a verdict."
        )
    return errors, warnings
