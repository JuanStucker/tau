"""A deterministic, offline stand-in for the model.

Used by ``tau demo`` and by the test suite so the pipeline, review flow,
authorisation gate and delivery path can all be exercised end to end with no API
key, no network, and no cost. It is intentionally crude — it exists to prove the
plumbing, not the judgement.
"""

from __future__ import annotations

import re
from typing import Any

from .llm import Assessment
from .matching import build_terms

_REFS_RE = re.compile(r"Candidate project references:\s*(.+)")
_ITEM_RE = re.compile(
    r"<<<SOURCE ITEM — UNTRUSTED CONTENT>>>(.*?)<<<END SOURCE ITEM>>>", re.DOTALL
)

_TYPE_HINTS = (
    ("security", ("vulnerability", "cve", "security note", "patch", "exploit")),
    ("deprecation", ("deprecat", "end of maintenance", "sunset", "withdraw")),
    ("regulatory", ("directive", "regulation", "mandate", "compliance", "law", "vida")),
    ("product_release", ("release", "version", "feature pack", "available now")),
    ("roadmap", ("roadmap", "planned", "will introduce", "upcoming")),
)
_URGENT_HINTS = ("immediate", "deadline", "mandatory", "critical", "by 1 ", "must be")


class StubClassifier:
    """Scores candidates by literal profile-term overlap."""

    def __init__(
        self, projects: list[dict[str, Any]], topics: dict[str, dict[str, Any]]
    ) -> None:
        self._projects = {p["ref"]: p for p in projects}
        self._topics = topics
        self.calls = 0

    def classify(
        self, system_prompt: str, user_message: str, *, run_id: int | None = None
    ) -> Assessment:
        self.calls += 1

        refs_match = _REFS_RE.search(user_message)
        refs = (
            [r.strip() for r in refs_match.group(1).split(",") if r.strip()]
            if refs_match
            else []
        )
        item_match = _ITEM_RE.search(user_message)
        text = item_match.group(1) if item_match else user_message
        lowered = text.lower()

        change_type = "other"
        for candidate_type, hints in _TYPE_HINTS:
            if any(hint in lowered for hint in hints):
                change_type = candidate_type
                break
        urgent = any(hint in lowered for hint in _URGENT_HINTS)

        title = ""
        for line in text.splitlines():
            if line.startswith("title:"):
                title = line[len("title:") :].strip()
                break

        assessments = []
        for ref in refs:
            project = self._projects.get(ref)
            if project is None:
                continue
            hits = [
                term.text
                for term in build_terms(project, self._topics)
                if term.pattern.search(text)
            ]
            # Spread scores across the range so thresholds are visible in the
            # demo. Real scoring is the model's job.
            relevance = min(95, 30 + 10 * len(hits))
            relevant = len(hits) >= 2
            assessments.append(
                {
                    "project_ref": ref,
                    "relevant": relevant,
                    "relevance": relevance,
                    "urgency": "high" if (urgent and relevant) else "medium"
                    if relevant
                    else "low",
                    "confidence": "high"
                    if len(hits) >= 3
                    else "medium"
                    if hits
                    else "low",
                    "uncertain": len(hits) < 2,
                    "reason": (
                        "The item names "
                        + ", ".join(hits[:3])
                        + ", which appear in this project's profile."
                        if hits
                        else "No profile element from this project appears in the item."
                    ),
                    "recommended_action": (
                        "Check whether the project's current configuration is affected "
                        "and note it in the next status call."
                        if relevant
                        else None
                    ),
                }
            )

        return Assessment(
            {
                "change_summary": title or "Change reported by a monitored source",
                "change_type": change_type,
                "effective_date": None,
                "assessments": assessments,
            },
            stop_reason="end_turn",
            served_by_model="stub-offline",
            cost_usd=0.0,
        )
