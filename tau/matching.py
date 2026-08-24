"""Deterministic pre-filter.

This runs before any model call. Its job is to answer "could this item plausibly
concern this project?" using nothing but literal term matching against the
project profile. Only items that clear the bar are worth paying an LLM for, which
is what keeps cost proportional to signal rather than to feed volume.

It is deliberately cheap and slightly over-inclusive: the LLM stage is what
decides actual relevance.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable

# Weight per profile dimension. Products, modules and regulatory topics are the
# strongest signals; technologies are common enough to be weaker on their own.
FIELD_WEIGHTS: dict[str, float] = {
    "sap_products": 3.0,
    "sap_modules": 3.0,
    "regulatory_topics": 3.0,
    "technologies": 2.0,
    "topic_keywords": 2.0,
}
TITLE_MULTIPLIER = 2.0


@dataclass(frozen=True)
class Term:
    text: str
    field: str
    pattern: re.Pattern[str]

    @property
    def weight(self) -> float:
        return FIELD_WEIGHTS.get(self.field, 1.0)


@dataclass
class Candidate:
    project_id: str
    project_ref: str
    rule_score: float
    matched_terms: list[str]


def _compile(term: str) -> re.Pattern[str]:
    # Lookarounds rather than \b so terms containing punctuation (S/4HANA,
    # e-invoicing) still anchor correctly at both ends.
    return re.compile(rf"(?<!\w){re.escape(term)}(?!\w)", re.IGNORECASE)


def build_terms(
    project: dict[str, Any], topics: dict[str, dict[str, Any]]
) -> list[Term]:
    terms: list[Term] = []
    seen: set[tuple[str, str]] = set()
    profile = project.get("profile") or {}

    def add(values: Iterable[str], field: str) -> None:
        for value in values:
            text = (value or "").strip()
            if not text or (text.lower(), field) in seen:
                continue
            seen.add((text.lower(), field))
            terms.append(Term(text=text, field=field, pattern=_compile(text)))

    add(profile.get("sap_products") or [], "sap_products")
    add(profile.get("sap_modules") or [], "sap_modules")
    add(profile.get("technologies") or [], "technologies")
    add(profile.get("regulatory_topics") or [], "regulatory_topics")
    for topic_id in project.get("topics") or []:
        topic = topics.get(topic_id)
        if topic:
            add(topic.get("keywords") or [], "topic_keywords")
    return terms


def prefilter(
    item: dict[str, Any],
    projects: list[dict[str, Any]],
    topics: dict[str, dict[str, Any]],
    *,
    min_hits: int = 1,
) -> list[Candidate]:
    """Return the projects an item could plausibly concern, best match first."""
    title = item.get("title") or ""
    haystack = "\n".join(
        part for part in (item.get("summary"), item.get("body")) if part
    )

    candidates: list[Candidate] = []
    for project in projects:
        score = 0.0
        matched: list[str] = []
        for term in build_terms(project, topics):
            in_title = bool(term.pattern.search(title))
            in_body = bool(term.pattern.search(haystack))
            if not (in_title or in_body):
                continue
            matched.append(term.text)
            score += term.weight * (TITLE_MULTIPLIER if in_title else 1.0)
        if len(matched) >= min_hits:
            candidates.append(
                Candidate(
                    project_id=project["id"],
                    project_ref=project["ref"],
                    rule_score=round(score, 2),
                    matched_terms=sorted(matched),
                )
            )

    candidates.sort(key=lambda c: (-c.rule_score, c.project_ref))
    return candidates
