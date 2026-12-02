"""Opaque runtime session metadata store (ADR-007)."""

from __future__ import annotations

from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field


class SessionRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    runtime_id: str
    session_id: str
    task_id: str
    profile: str
    active: bool = True
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class RuntimeSessionRegistry:
    def __init__(self) -> None:
        self._sessions: dict[str, SessionRecord] = {}

    def register(self, record: SessionRecord) -> None:
        self._sessions[f"{record.runtime_id}:{record.session_id}"] = record

    def get(self, runtime_id: str, session_id: str) -> SessionRecord | None:
        rec = self._sessions.get(f"{runtime_id}:{session_id}")
        return rec if (rec and rec.active) else None

    def invalidate_runtime_sessions(self, runtime_id: str | None = None) -> int:
        count = 0
        for rec in self._sessions.values():
            if (runtime_id is None or rec.runtime_id == runtime_id) and rec.active:
                rec.active = False
                count += 1
        return count

    def delete_all_vendor_sessions(self, *, keep_runtime_ids: set[str] | None = None) -> int:
        """Delete vendor-specific runtime sessions (Scenario M11 Anti-Lock-In test)."""
        keep = keep_runtime_ids or set()
        to_delete = [
            key
            for key, rec in self._sessions.items()
            if rec.runtime_id not in keep
        ]
        for key in to_delete:
            del self._sessions[key]
        return len(to_delete)

    def delete_all_sessions(self) -> int:
        count = len(self._sessions)
        self._sessions.clear()
        return count
