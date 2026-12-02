"""Passive ADR-008 telemetry recording (strictly zero runtime scoring in V1)."""

from __future__ import annotations

from control_plane.persistence.postgres_state import PostgresStateStore
from control_plane.runtimes.contracts import AgentResult


def record_agent_telemetry(pg_store: PostgresStateStore, task_id: str, result: AgentResult) -> None:
    pg_store.record_usage_telemetry(
        task_id=task_id,
        profile=result.profile.value,
        runtime_id=result.runtime_id,
        tokens_used=result.tokens_used,
        tool_calls=result.tool_calls_used,
        duration_ms=result.duration_ms,
        cost_usd=None,
    )
