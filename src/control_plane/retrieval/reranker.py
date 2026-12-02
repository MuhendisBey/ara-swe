"""Evidence-aware hybrid GraphRAG reranker (Addendum B.3)."""

from __future__ import annotations

import re
from datetime import UTC, datetime

from control_plane.domain.urns import ConflictStatus, ScopeLevel
from control_plane.memory.contracts import MemoryHit


def compute_lexical_relevance(query_text: str, statement: str, summary: str) -> float:
    q_tokens = set(re.findall(r"[a-z0-9_]+", query_text.lower()))
    if not q_tokens:
        return 0.0
    doc_tokens = set(re.findall(r"[a-z0-9_]+", f"{statement} {summary}".lower()))
    return min(1.0, len(q_tokens & doc_tokens) / len(q_tokens))


def compute_scope_match(source_scope: ScopeLevel, allowed_scopes: list[ScopeLevel]) -> float:
    if source_scope not in allowed_scopes:
        return 0.0
    weights = {
        ScopeLevel.L1_TEAM: 1.0,
        ScopeLevel.L0_EXECUTION: 0.9,
        ScopeLevel.L2_DOMAIN: 0.85,
        ScopeLevel.L3_ORG: 0.75,
        ScopeLevel.L4_EXTERNAL: 0.6,
    }
    return weights.get(source_scope, 0.5)


def rerank_hits(
    hits: list[MemoryHit],
    *,
    query_text: str,
    allowed_scopes: list[ScopeLevel],
    semantic_scores: dict[str, float] | None = None,
    graph_proximity_scores: dict[str, float] | None = None,
) -> list[MemoryHit]:
    semantic_scores = semantic_scores or {}
    graph_proximity_scores = graph_proximity_scores or {}
    now = datetime.now(UTC)

    rescored: list[MemoryHit] = []
    for hit in hits:
        entry = hit.entry
        semantic_rel = min(1.0, max(0.0, semantic_scores.get(entry.memory_id, hit.score)))
        lexical_rel = compute_lexical_relevance(query_text, entry.statement, entry.summary)
        scope_match = compute_scope_match(entry.scope_type, allowed_scopes)
        evidence_strength = min(1.0, len(entry.evidence_refs) * 0.5)
        confidence = entry.confidence
        historical_utility = entry.historical_utility
        age_days = max(0.0, (now - entry.validity.observed_at).total_seconds() / 86400.0)
        recency = max(0.0, 1.0 - min(age_days, 90.0) / 90.0)
        graph_prox = graph_proximity_scores.get(entry.memory_id, 0.5 if entry.applies_to_urns else 0.0)

        contradiction_penalty = 0.25 if entry.conflict_status == ConflictStatus.CONTRADICTORY else 0.0
        staleness_penalty = 0.30 if hit.is_stale else 0.0

        final_score = (
            0.25 * semantic_rel
            + 0.10 * lexical_rel
            + 0.20 * scope_match
            + 0.15 * evidence_strength
            + 0.10 * confidence
            + 0.10 * historical_utility
            + 0.05 * recency
            + 0.05 * graph_prox
            - contradiction_penalty
            - staleness_penalty
        )
        rescored.append(hit.model_copy(update={"score": round(final_score, 6)}))

    return sorted(rescored, key=lambda h: h.score, reverse=True)
