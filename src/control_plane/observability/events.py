"""Control Plane event construction helpers."""

from __future__ import annotations

from typing import Any

from ulid import ULID

from control_plane.domain.events import ControlPlaneEvent


def make_event(
    *,
    task_id: str,
    correlation_id: str,
    event_type: str,
    actor: str,
    state_version: int,
    causation_id: str | None = None,
    payload: dict[str, Any] | None = None,
    target_entity_ids: list[str] | None = None,
) -> ControlPlaneEvent:
    return ControlPlaneEvent(
        event_id=str(ULID()),
        task_id=task_id,
        correlation_id=correlation_id,
        causation_id=causation_id,
        event_type=event_type,
        actor=actor,
        state_version=state_version,
        payload=payload or {},
        target_entity_ids=target_entity_ids or [],
    )
