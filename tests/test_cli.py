"""The command surface, driven the way a user drives it.

These call ``main(argv)`` with real argument strings, so a flag that is only
accepted in one position — or a subcommand wired to the wrong handler — fails
here rather than in someone's terminal.
"""

from __future__ import annotations

import json

import pytest
import yaml

from tau.cli import main
from tests.conftest import FIXTURE_ITEMS, base_config


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """A complete on-disk project: config YAML, fixtures, and env pointing at it."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    cfg = base_config()
    for name in ("clients", "topics", "channels", "sources"):
        (config_dir / f"{name}.yaml").write_text(
            yaml.safe_dump(cfg[name]), encoding="utf-8"
        )

    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    (fixtures / "items.json").write_text(json.dumps(FIXTURE_ITEMS), encoding="utf-8")

    monkeypatch.setenv("TAU_DB", str(tmp_path / "tau.sqlite3"))
    monkeypatch.setenv("TAU_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("TAU_FIXTURES_DIR", str(fixtures))
    monkeypatch.setenv("TAU_OUTBOX_DIR", str(tmp_path / "outbox"))
    monkeypatch.setenv("TAU_DRY_RUN", "1")
    monkeypatch.setenv("TAU_RELEVANCE_THRESHOLD", "0")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    return tmp_path


def test_commands_run_before_init_fail_clearly(workspace, capsys):
    with pytest.raises(SystemExit) as excinfo:
        main(["stats"])
    assert "tau init" in str(excinfo.value)


def test_full_walkthrough(workspace, capsys):
    assert main(["validate"]) == 0
    assert main(["init"]) == 0
    assert main(["sync"]) == 0
    assert main(["doctor"]) == 0
    assert main(["run", "--offline", "--force"]) == 0

    capsys.readouterr()
    assert main(["review", "list"]) == 0
    listing = capsys.readouterr().out
    assert "pending" in listing

    # Approve the first pending match and publish it.
    assert main(["review", "deck", "-o", str(workspace / "deck.html")]) == 0
    assert (workspace / "deck.html").exists()

    capsys.readouterr()
    assert main(["--json", "review", "list"]) == 0
    matches = json.loads(capsys.readouterr().out)
    assert matches
    match_id = matches[0]["id"]

    assert main(["review", "approve", str(match_id), "--reviewer", "tester"]) == 0
    assert main(["publish"]) == 0
    assert list((workspace / "outbox").glob("*.json"))

    assert main(["stats"]) == 0
    assert main(["tune"]) == 0
    assert main(["health"]) == 0


@pytest.mark.parametrize(
    "argv",
    [
        ["stats", "--json"],
        ["--json", "stats"],
        ["health", "--json"],
        ["tune", "--json"],
        ["doctor", "--json"],
    ],
)
def test_json_flag_works_on_either_side_of_the_subcommand(workspace, capsys, argv):
    main(["init"])
    capsys.readouterr()
    assert main(argv) == 0
    payload = capsys.readouterr().out
    assert isinstance(json.loads(payload), dict)


def test_run_json_output_is_parseable(workspace, capsys):
    main(["init"])
    capsys.readouterr()
    assert main(["run", "--offline", "--force", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["items_new"] == 3
    assert report["status"] == "ok"


def test_run_limit_is_respected(workspace, capsys):
    main(["init"])
    capsys.readouterr()
    main(["run", "--offline", "--force", "--limit", "1", "--json"])
    report = json.loads(capsys.readouterr().out)
    assert report["items_classified"] <= 1


def test_run_without_credentials_fails_cleanly(workspace, capsys):
    """No provider configuration and no --offline: report it, do not traceback.

    This must fail before any source is fetched, so nothing is half-done.
    """
    main(["init"])
    capsys.readouterr()
    code = main(["run", "--force"])
    err = capsys.readouterr().err
    assert code == 2
    assert "AZURE_OPENAI_ENDPOINT" in err
    assert "--offline" in err


def test_offline_run_needs_no_provider_configuration(workspace, capsys):
    main(["init"])
    capsys.readouterr()
    assert main(["run", "--offline", "--force", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["items_new"] == 3


def test_health_ignores_a_never_checked_source(workspace, capsys):
    """Right after init nothing has run yet — that is not a failure."""
    main(["init"])
    capsys.readouterr()
    assert main(["--json", "health"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["never_checked_sources"], "still reported, just not fatal"


def test_invalid_configuration_is_reported(workspace, capsys):
    config_dir = workspace / "config"
    cfg = base_config()
    cfg["clients"]["clients"][0]["projects"][0]["channels"] = ["missing-channel"]
    (config_dir / "clients.yaml").write_text(
        yaml.safe_dump(cfg["clients"]), encoding="utf-8"
    )
    assert main(["validate"]) == 1
    assert "missing-channel" in capsys.readouterr().out


def test_review_rejects_unknown_match_id(workspace, capsys):
    main(["init"])
    main(["run", "--offline", "--force"])
    assert main(["review", "approve", "9999", "--reviewer", "tester"]) == 1
    assert "no match with id" in capsys.readouterr().err


def test_feedback_rejects_unknown_notification(workspace, capsys):
    main(["init"])
    assert main(["feedback", "4242", "--verdict", "relevant"]) == 1
    assert "no notification" in capsys.readouterr().err


def test_unknown_verdict_is_rejected_by_the_parser(workspace):
    with pytest.raises(SystemExit):
        main(["feedback", "1", "--verdict", "sort-of-relevant"])


def test_health_signals_failure_when_a_source_is_broken(workspace, capsys):
    config_dir = workspace / "config"
    cfg = base_config()
    cfg["sources"]["sources"].append(
        {
            "id": "broken",
            "name": "Broken",
            "kind": "fixture",
            "enabled": True,
            "poll_hours": 0,
            "config": {"file": "absent.json"},
        }
    )
    (config_dir / "sources.yaml").write_text(
        yaml.safe_dump(cfg["sources"]), encoding="utf-8"
    )
    main(["init"])
    capsys.readouterr()
    assert main(["run", "--offline", "--force", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "partial"
    # A non-zero exit is how a scheduler learns something needs attention.
    assert main(["health"]) == 1
