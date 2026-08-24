from __future__ import annotations

from tau.matching import prefilter
from tau.registry import active_projects, topics_by_id


def _item(title: str, body: str = "") -> dict:
    return {"title": title, "summary": None, "body": body}


def test_matches_the_right_projects(conn):
    projects = active_projects(conn)
    topics = topics_by_id(conn)
    candidates = prefilter(
        _item(
            "ViDA confirms e-invoicing timeline",
            "Peppol exchange affects FI-AR postings.",
        ),
        projects,
        topics,
    )
    refs = {c.project_ref for c in candidates}
    assert "PRJ-902" in refs
    assert "PRJ-903" not in refs


def test_unrelated_item_produces_no_candidates(conn):
    candidates = prefilter(
        _item(
            "Sponsorship agreement extended",
            "Stadium naming rights were extended for three seasons.",
        ),
        active_projects(conn),
        topics_by_id(conn),
    )
    assert candidates == []


def test_short_module_codes_do_not_match_inside_words(conn):
    """'CO' must not match 'COMPANY' or 'CONTROL'."""
    candidates = prefilter(
        _item("CONTROL of COMPANY data", "Comparison of CONFIGURATION options."),
        active_projects(conn),
        topics_by_id(conn),
    )
    assert candidates == []


def test_terms_with_punctuation_match(conn):
    candidates = prefilter(
        _item("Upgrade path for SAP S/4HANA"),
        active_projects(conn),
        topics_by_id(conn),
    )
    assert {c.project_ref for c in candidates} >= {"PRJ-901", "PRJ-903"}


def test_title_hits_outrank_body_hits(conn):
    projects = active_projects(conn)
    topics = topics_by_id(conn)
    in_title = prefilter(_item("ViDA update"), projects, topics)
    in_body = prefilter(_item("Weekly digest", "ViDA update"), projects, topics)
    assert in_title[0].rule_score > in_body[0].rule_score


def test_min_hits_gate(conn):
    projects = active_projects(conn)
    topics = topics_by_id(conn)
    item = _item("A note on ABAP")
    assert prefilter(item, projects, topics, min_hits=1)
    assert prefilter(item, projects, topics, min_hits=3) == []


def test_matched_terms_are_reported_for_traceability(conn):
    candidates = prefilter(
        _item("ViDA and Peppol"), active_projects(conn), topics_by_id(conn)
    )
    einv = next(c for c in candidates if c.project_ref == "PRJ-902")
    assert "ViDA" in einv.matched_terms
    assert "Peppol" in einv.matched_terms
