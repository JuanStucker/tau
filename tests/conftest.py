from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tau.config import Settings
from tau.db import connect, init_db
from tau.registry import sync_config

REPO_ROOT = Path(__file__).resolve().parent.parent


def base_config() -> dict:
    """A minimal two-client configuration used by most tests."""
    return {
        "clients": {
            "clients": [
                {
                    "id": "cl-one",
                    "name": "Alpha Werke AG",
                    "industry": "Utilities",
                    "competence_center": "cc-finance",
                    "visibility_group": "cc-finance",
                    "projects": [
                        {
                            "id": "pr-conv",
                            "ref": "PRJ-901",
                            "name": "Confidential conversion programme",
                            "sap_products": ["SAP S/4HANA"],
                            "sap_modules": ["FI", "CO"],
                            "technologies": ["ABAP"],
                            "regulatory_topics": [],
                            "topics": ["t-s4"],
                            "channels": ["chan-finance"],
                        },
                        {
                            "id": "pr-einv",
                            "ref": "PRJ-902",
                            "name": "E-invoicing rollout",
                            "sap_products": ["SAP Document and Reporting Compliance"],
                            "sap_modules": ["FI-AR"],
                            "technologies": ["Peppol"],
                            "regulatory_topics": ["ViDA", "e-invoicing"],
                            "topics": ["t-einv"],
                            "channels": ["chan-finance"],
                        },
                    ],
                },
                {
                    "id": "cl-two",
                    "name": "Beta Bank SE",
                    "industry": "Financial services",
                    "competence_center": "cc-banking",
                    "visibility_group": "cc-banking",
                    "projects": [
                        {
                            "id": "pr-bank",
                            "ref": "PRJ-903",
                            "name": "Core banking migration",
                            "sap_products": ["SAP S/4HANA"],
                            "sap_modules": ["Bank Account Management"],
                            "technologies": ["ABAP"],
                            "regulatory_topics": ["DORA"],
                            "topics": [],
                            # Mapped to a channel that is NOT authorised for
                            # cc-banking — the authorisation gate must catch it.
                            "channels": ["chan-finance"],
                        }
                    ],
                },
            ]
        },
        "topics": {
            "topics": [
                {
                    "id": "t-s4",
                    "name": "S/4HANA lifecycle",
                    "keywords": ["S/4HANA", "release upgrade"],
                },
                {
                    "id": "t-einv",
                    "name": "E-invoicing",
                    "keywords": ["ViDA", "e-invoicing", "Peppol"],
                },
            ]
        },
        "channels": {
            "channels": [
                {
                    "id": "chan-finance",
                    "name": "CC Finance updates",
                    "webhook_env": "TAU_TEST_WEBHOOK",
                    "cadence": "immediate",
                    "visibility_groups": ["cc-finance"],
                }
            ]
        },
        "sources": {
            "sources": [
                {
                    "id": "src-fixture",
                    "name": "Test items",
                    "kind": "fixture",
                    "priority": 1,
                    "poll_hours": 0,
                    "enabled": True,
                    "config": {"file": "items.json"},
                }
            ]
        },
    }


FIXTURE_ITEMS = {
    "items": [
        {
            "id": "t-001",
            "url": "https://example.invalid/vida",
            "published_at": "2026-07-14T08:00:00+00:00",
            "title": "ViDA confirms e-invoicing mandate timeline",
            "summary": "Digital reporting requirements confirmed.",
            "body": (
                "The ViDA package confirms digital reporting requirements and "
                "allows member states to mandate e-invoicing. Peppol based "
                "exchange remains the common route for FI-AR postings."
            ),
        },
        {
            "id": "t-002",
            "url": "https://example.invalid/s4",
            "published_at": "2026-07-20T08:00:00+00:00",
            "title": "SAP S/4HANA release upgrade guidance updated",
            "summary": "Guidance for the release upgrade path.",
            "body": (
                "New guidance covers the S/4HANA release upgrade path. Custom "
                "ABAP in FI and CO should be reviewed before conversion."
            ),
        },
        {
            "id": "t-003",
            "url": "https://example.invalid/unrelated",
            "published_at": "2026-07-21T08:00:00+00:00",
            "title": "Sponsorship agreement extended for three seasons",
            "summary": "Naming rights extended.",
            "body": (
                "A sponsorship agreement covering stadium naming rights was "
                "extended. Commercial terms were not disclosed."
            ),
        },
    ]
}


@pytest.fixture(autouse=True)
def isolate_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the developer's real configuration out of the tests.

    ``tau`` loads ``.env`` on startup, so without this a test that calls
    ``main()`` would inherit real credentials and a real deployment name — making
    results depend on the machine, and risking a live API call from a test run.
    """
    monkeypatch.setenv("TAU_ENV_FILE", str(tmp_path / "no-such.env"))
    for name in list(os.environ):
        if name.startswith(("TAU_", "AZURE_OPENAI_", "ANTHROPIC_")):
            if name != "TAU_ENV_FILE":
                monkeypatch.delenv(name, raising=False)


@pytest.fixture
def fixtures_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "fixtures"
    directory.mkdir()
    (directory / "items.json").write_text(
        json.dumps(FIXTURE_ITEMS), encoding="utf-8"
    )
    return directory


@pytest.fixture
def settings(tmp_path: Path, fixtures_dir: Path) -> Settings:
    """Provider-independent settings for pipeline, review and delivery tests.

    Pinned to the Anthropic provider with an explicit model so cost assertions
    have known rates; the provider is irrelevant to everything these tests cover.
    """
    return Settings(
        db_path=tmp_path / "tau.sqlite3",
        config_dir=tmp_path / "config",
        fixtures_dir=fixtures_dir,
        outbox_dir=tmp_path / "outbox",
        provider="anthropic",
        model="claude-opus-5",
    )


@pytest.fixture
def azure_settings(tmp_path: Path, fixtures_dir: Path) -> Settings:
    return Settings(
        db_path=tmp_path / "tau.sqlite3",
        config_dir=tmp_path / "config",
        fixtures_dir=fixtures_dir,
        outbox_dir=tmp_path / "outbox",
        provider="azure_openai",
        model="gpt-5-relevance",  # a deployment name, not a model id
        azure_endpoint="https://demo-resource.openai.azure.com",
        price_input=2.0,
        price_output=8.0,
        price_cached_input=0.2,
    )


@pytest.fixture
def conn(settings: Settings):
    connection = connect(settings.db_path)
    init_db(connection)
    sync_config(connection, base_config())
    yield connection
    connection.close()
