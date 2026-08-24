from __future__ import annotations

import copy

import pytest

from tau.config import (
    REPO_ROOT,
    Settings,
    lint_config,
    load_config,
    validate_config,
)
from tests.conftest import base_config


def test_shipped_configuration_is_valid():
    """The sample configuration in config/ must load cleanly and lint clean."""
    cfg = load_config(REPO_ROOT / "config")
    assert validate_config(cfg) == []
    assert lint_config(cfg) == []
    projects = [
        project
        for client in cfg["clients"]["clients"]
        for project in client["projects"]
    ]
    assert 5 <= len(projects) <= 10, "MVP scope is five to ten projects"


def test_unknown_channel_is_rejected():
    cfg = base_config()
    cfg["clients"]["clients"][0]["projects"][0]["channels"] = ["nope"]
    problems = validate_config(cfg)
    assert any("unknown channel nope" in p for p in problems)


def test_unknown_topic_is_rejected():
    cfg = base_config()
    cfg["clients"]["clients"][0]["projects"][0]["topics"] = ["t-missing"]
    assert any("unknown topic" in p for p in validate_config(cfg))


def test_missing_pseudonym_is_rejected():
    cfg = base_config()
    del cfg["clients"]["clients"][0]["projects"][0]["ref"]
    assert any("pseudonymous 'ref'" in p for p in validate_config(cfg))


def test_duplicate_project_id_is_rejected():
    cfg = base_config()
    duplicate = copy.deepcopy(cfg["clients"]["clients"][0]["projects"][0])
    duplicate["ref"] = "PRJ-999"
    cfg["clients"]["clients"][0]["projects"].append(duplicate)
    assert any("duplicate project id" in p for p in validate_config(cfg))


def test_duplicate_pseudonym_is_rejected():
    """Two projects sharing a ref would make the model's answers ambiguous."""
    cfg = base_config()
    cfg["clients"]["clients"][1]["projects"][0]["ref"] = "PRJ-901"
    assert any("duplicate project ref" in p for p in validate_config(cfg))


def test_misrouted_mapping_loads_but_warns():
    """The conftest fixture deliberately maps cc-banking to a cc-finance channel.

    It must load — delivery is the enforcement point — but it must be warned about.
    """
    cfg = base_config()
    assert validate_config(cfg) == []
    warnings = lint_config(cfg)
    assert any("will be blocked at delivery" in w for w in warnings)
    assert any("pr-bank" in w for w in warnings)


def test_orphan_visibility_group_warns():
    cfg = base_config()
    cfg["clients"]["clients"][0]["visibility_group"] = "orphan-group"
    cfg["clients"]["clients"][0]["projects"][0]["visibility_group"] = "orphan-group"
    warnings = lint_config(cfg)
    assert any("no channel is authorised to receive" in w for w in warnings)


def test_project_without_a_channel_warns():
    cfg = base_config()
    cfg["clients"]["clients"][0]["projects"][0]["channels"] = []
    assert any("no channel mapped" in w for w in lint_config(cfg))


def test_all_sources_disabled_warns():
    cfg = base_config()
    for source in cfg["sources"]["sources"]:
        source["enabled"] = False
    assert any("no source is enabled" in w for w in lint_config(cfg))


def test_rss_source_without_url_is_rejected():
    cfg = base_config()
    cfg["sources"]["sources"].append(
        {"id": "bad", "name": "Bad", "kind": "rss", "enabled": True}
    )
    assert any("requires a url" in p for p in validate_config(cfg))


def test_cost_model_accounts_for_cache_tiers():
    settings = Settings(provider="anthropic", model="claude-opus-5")
    uncached = settings.cost_usd(input_tokens=1_000_000, output_tokens=0)
    cached = settings.cost_usd(
        input_tokens=0, output_tokens=0, cache_read_tokens=1_000_000
    )
    written = settings.cost_usd(
        input_tokens=0, output_tokens=0, cache_write_tokens=1_000_000
    )
    assert uncached == 5.0
    assert cached == 0.5           # cache reads are a tenth of input price
    assert written == 6.25         # writes carry a 1.25x premium
    assert cached < uncached < written


def test_output_tokens_are_priced_higher_than_input():
    settings = Settings(provider="anthropic", model="claude-opus-5")
    assert settings.cost_usd(0, 1_000_000) == 25.0


def test_unpriced_model_reports_zero_and_says_so():
    """Better a visible zero than a confidently wrong number.

    Azure prices are deployment-specific, so guessing them would make cost
    reports look authoritative while being wrong.
    """
    settings = Settings(provider="azure_openai", model="my-deployment")
    assert settings.pricing_configured() is False
    assert settings.cost_usd(1_000_000, 1_000_000) == 0.0


def test_price_overrides_are_used():
    settings = Settings(
        provider="azure_openai",
        model="my-deployment",
        price_input=2.0,
        price_output=8.0,
        price_cached_input=0.2,
    )
    assert settings.pricing_configured() is True
    assert settings.cost_usd(1_000_000, 0) == 2.0
    assert settings.cost_usd(0, 1_000_000) == 8.0
    assert settings.cost_usd(0, 0, cache_read_tokens=1_000_000) == pytest.approx(0.2)


def test_cached_input_defaults_to_a_tenth_of_input():
    settings = Settings(provider="azure_openai", model="d", price_input=10.0, price_output=1.0)
    assert settings.cost_usd(0, 0, cache_read_tokens=1_000_000) == pytest.approx(1.0)


def test_override_beats_the_price_table():
    settings = Settings(provider="anthropic", model="claude-opus-5", price_input=1.0)
    assert settings.cost_usd(1_000_000, 0) == 1.0


def test_unknown_provider_is_rejected():
    with pytest.raises(ValueError, match="TAU_PROVIDER must be one of"):
        Settings(provider="gopher")


def test_anthropic_gets_a_default_model_azure_does_not():
    assert Settings(provider="anthropic").model == "claude-opus-5"
    # A deployment name cannot be guessed, so it must stay empty and be caught.
    assert Settings(provider="azure_openai").model == ""
