"""Loading .env, and reporting the mistakes people actually make in it."""

from __future__ import annotations

from tau.config import load_env_file


def test_values_are_loaded(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("TAU_MODEL=my-deployment\n", encoding="utf-8")
    monkeypatch.delenv("TAU_MODEL", raising=False)
    assert load_env_file(env) == []
    import os

    assert os.environ["TAU_MODEL"] == "my-deployment"


def test_real_environment_wins_over_the_file(tmp_path, monkeypatch):
    """So a scheduler or CI can override without editing the file."""
    env = tmp_path / ".env"
    env.write_text("TAU_MODEL=from-file\n", encoding="utf-8")
    monkeypatch.setenv("TAU_MODEL", "from-environment")
    load_env_file(env)
    import os

    assert os.environ["TAU_MODEL"] == "from-environment"


def test_comments_blanks_and_export_prefix(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text(
        "# a comment\n\n   \nexport TAU_MODEL=deployed\n", encoding="utf-8"
    )
    monkeypatch.delenv("TAU_MODEL", raising=False)
    assert load_env_file(env) == []
    import os

    assert os.environ["TAU_MODEL"] == "deployed"


def test_quotes_are_stripped(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text('TAU_MODEL="quoted-name"\n', encoding="utf-8")
    monkeypatch.delenv("TAU_MODEL", raising=False)
    load_env_file(env)
    import os

    assert os.environ["TAU_MODEL"] == "quoted-name"


def test_a_value_wrapped_across_two_lines_is_reported(tmp_path):
    """The exact mistake that produces a truncated key and a baffling 401."""
    env = tmp_path / ".env"
    env.write_text(
        "AZURE_OPENAI_API_KEY=firsthalfofthekey\nsecondhalfofthekey\n",
        encoding="utf-8",
    )
    problems = load_env_file(env)
    assert len(problems) == 1
    assert "line 2" in problems[0]
    assert "truncated" in problems[0]


def test_missing_file_is_not_an_error(tmp_path):
    assert load_env_file(tmp_path / "absent") == []


def test_empty_name_is_reported(tmp_path):
    env = tmp_path / ".env"
    env.write_text("=orphan\n", encoding="utf-8")
    assert any("empty name" in p for p in load_env_file(env))
