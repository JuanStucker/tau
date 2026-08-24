from __future__ import annotations

from tau.llm import Assessment
from tau.pipeline import run_pipeline
from tau.registry import active_projects, topics_by_id
from tau.stub import StubClassifier


def _stub(conn) -> StubClassifier:
    return StubClassifier(active_projects(conn), topics_by_id(conn))


def test_run_ingests_and_matches(conn, settings):
    report = run_pipeline(conn, settings, _stub(conn), force=True)
    assert report.status == "ok"
    assert report.items_new == 3
    # The sponsorship item hits no profile term, so it never reaches the model.
    assert report.items_skipped_by_rules == 1
    assert report.items_classified == 2
    assert report.matches_created > 0


def test_cost_gate_keeps_llm_calls_below_item_count(conn, settings):
    stub = _stub(conn)
    run_pipeline(conn, settings, stub, force=True)
    # One call per surviving item, not one per (item, project) pair.
    assert stub.calls == 2


def test_second_run_is_a_no_op(conn, settings):
    run_pipeline(conn, settings, _stub(conn), force=True)
    second = run_pipeline(conn, settings, _stub(conn), force=True)
    assert second.items_new == 0
    assert second.matches_created == 0


def test_changed_content_is_treated_as_new(conn, settings, fixtures_dir):
    import json

    run_pipeline(conn, settings, _stub(conn), force=True)
    payload = json.loads((fixtures_dir / "items.json").read_text(encoding="utf-8"))
    payload["items"][0]["body"] += " An amendment was published."
    (fixtures_dir / "items.json").write_text(json.dumps(payload), encoding="utf-8")

    second = run_pipeline(conn, settings, _stub(conn), force=True)
    assert second.items_new == 1


def test_threshold_suppresses_weak_matches(conn, settings):
    settings.relevance_threshold = 60

    class WeakMatch:
        def classify(self, system_prompt, user_message, *, run_id=None):
            return Assessment(
                {
                    "change_summary": "A tangentially related change",
                    "change_type": "other",
                    "effective_date": None,
                    "assessments": [
                        {
                            "project_ref": "PRJ-901",
                            "relevant": True,
                            "relevance": 45,  # below the threshold
                            "urgency": "low",
                            "confidence": "high",
                            "uncertain": False,
                            "reason": "loose connection",
                            "recommended_action": None,
                        }
                    ],
                }
            )

    report = run_pipeline(conn, settings, WeakMatch(), force=True)
    assert report.matches_created == 0
    assert report.matches_suppressed > 0
    statuses = {
        row["status"]
        for row in conn.execute("SELECT DISTINCT status FROM matches")
    }
    assert statuses == {"suppressed"}


def test_low_confidence_is_suppressed(conn, settings):
    settings.min_confidence = "high"
    settings.relevance_threshold = 0

    class LowConfidence:
        def classify(self, system_prompt, user_message, *, run_id=None):
            return Assessment(
                {
                    "change_summary": "A change",
                    "change_type": "other",
                    "effective_date": None,
                    "assessments": [
                        {
                            "project_ref": "PRJ-901",
                            "relevant": True,
                            "relevance": 95,
                            "urgency": "high",
                            "confidence": "low",
                            "uncertain": True,
                            "reason": "guesswork",
                            "recommended_action": None,
                        }
                    ],
                }
            )

    report = run_pipeline(conn, settings, LowConfidence(), force=True)
    assert report.matches_created == 0
    assert report.matches_suppressed >= 1


def test_refusal_is_recorded_not_raised(conn, settings):
    class Refusing:
        def classify(self, system_prompt, user_message, *, run_id=None):
            return Assessment(
                None, refused=True, stop_reason="refusal", error="declined (cyber)"
            )

    report = run_pipeline(conn, settings, Refusing(), force=True)
    assert report.status == "partial"
    assert report.refusals == 2
    assert report.matches_created == 0
    assert any("declined" in p or "safety" in p for p in report.problems)
    actions = [
        row["action"] for row in conn.execute("SELECT action FROM audit")
    ]
    assert "classify.refused" in actions


def test_unknown_project_ref_is_reported_not_stored(conn, settings):
    class Hallucinating:
        def classify(self, system_prompt, user_message, *, run_id=None):
            return Assessment(
                {
                    "change_summary": "A change",
                    "change_type": "other",
                    "effective_date": None,
                    "assessments": [
                        {
                            "project_ref": "PRJ-DOES-NOT-EXIST",
                            "relevant": True,
                            "relevance": 99,
                            "urgency": "high",
                            "confidence": "high",
                            "uncertain": False,
                            "reason": "invented",
                            "recommended_action": None,
                        }
                    ],
                }
            )

    report = run_pipeline(conn, settings, Hallucinating(), force=True)
    assert report.matches_created == 0
    assert any("unknown project ref" in p for p in report.problems)
    assert conn.execute("SELECT COUNT(*) FROM matches").fetchone()[0] == 0


def test_relevance_is_clamped_to_range(conn, settings):
    class OutOfRange:
        def classify(self, system_prompt, user_message, *, run_id=None):
            return Assessment(
                {
                    "change_summary": "A change",
                    "change_type": "other",
                    "effective_date": None,
                    "assessments": [
                        {
                            "project_ref": "PRJ-901",
                            "relevant": True,
                            "relevance": 5000,
                            "urgency": "high",
                            "confidence": "high",
                            "uncertain": False,
                            "reason": "r",
                            "recommended_action": None,
                        }
                    ],
                }
            )

    run_pipeline(conn, settings, OutOfRange(), force=True)
    scores = [row["relevance"] for row in conn.execute("SELECT relevance FROM matches")]
    assert scores and max(scores) <= 100


def test_source_failure_does_not_abort_the_run(conn, settings):
    conn.execute(
        "INSERT INTO sources (id, name, kind, url, priority, poll_hours, enabled,"
        " config_json) VALUES ('broken', 'Broken feed', 'fixture', NULL, 0, 0, 1, ?)",
        ('{"file": "missing.json"}',),
    )
    conn.commit()
    report = run_pipeline(conn, settings, _stub(conn), force=True)
    assert report.status == "partial"
    assert report.sources_failed == 1
    # The healthy source still delivered.
    assert report.items_new == 3
    errors = conn.execute(
        "SELECT error FROM source_checks WHERE status = 'error'"
    ).fetchall()
    assert errors and "missing.json" in errors[0]["error"]


def test_llm_calls_are_accounted(conn, settings):
    class Costed:
        def classify(self, system_prompt, user_message, *, run_id=None):
            conn.execute(
                "INSERT INTO llm_calls (run_id, purpose, model, prompt_version,"
                " input_tokens, output_tokens, cost_usd, created_at)"
                " VALUES (?, 'relevance', 'test', 'v', 100, 50, 0.01, '2026-01-01')",
                (run_id,),
            )
            return Assessment(
                {
                    "change_summary": "s",
                    "change_type": "other",
                    "effective_date": None,
                    "assessments": [],
                },
                cost_usd=0.01,
            )

    report = run_pipeline(conn, settings, Costed(), force=True)
    assert report.cost_usd > 0
    rows = conn.execute("SELECT run_id FROM llm_calls").fetchall()
    assert rows and all(row["run_id"] == report.run_id for row in rows)
