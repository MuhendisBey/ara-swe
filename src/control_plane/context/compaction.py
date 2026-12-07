"""Control Plane token-budgeted compaction (ADR-007: separate from runtime compaction)."""

from __future__ import annotations

import math

from control_plane.runtimes.contracts import ContextPack


def estimate_tokens(text: str) -> int:
    return max(1, math.ceil(len(text) / 4))


def estimate_context_pack_tokens(pack: ContextPack) -> int:
    return estimate_tokens(pack.model_dump_json())


def compact_context_pack(pack: ContextPack) -> ContextPack:
    """Compact optional/secondary fields while preserving essential refs, findings, and checkpoint."""
    current = pack.model_copy(deep=True)
    tokens = estimate_context_pack_tokens(current)
    if tokens <= current.token_budget:
        return current.model_copy(update={"estimated_tokens": tokens, "compacted": False})

    # 1. Trim retrieved_knowledge incrementally from lowest-ranked end
    while tokens > current.token_budget and current.retrieved_knowledge:
        current.retrieved_knowledge.pop()
        tokens = estimate_context_pack_tokens(current)

    # 2. Trim simulated_impact beyond top 10
    if tokens > current.token_budget and len(current.simulated_impact) > 10:
        current.simulated_impact = current.simulated_impact[:10]
        tokens = estimate_context_pack_tokens(current)

    # 3. Trim extra debug fields if still above budget, preserving essential retry_delta, refs & findings
    if tokens > current.token_budget and current.extra:
        retry_delta = current.extra.get("retry_delta")
        current.extra = {"retry_delta": retry_delta} if retry_delta is not None else {}
        tokens = estimate_context_pack_tokens(current)

    return current.model_copy(update={"estimated_tokens": tokens, "compacted": True})
