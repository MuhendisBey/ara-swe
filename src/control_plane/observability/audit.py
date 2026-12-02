"""Audit trail verification helpers."""

from __future__ import annotations

from control_plane.domain.events import ControlPlaneEvent


def verify_monotonic_event_versions(events: list[ControlPlaneEvent]) -> bool:
    last = 0
    for evt in events:
        if evt.state_version < last:
            return False
        last = evt.state_version
    return True
