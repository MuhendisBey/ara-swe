"""Code-state validity and staleness detection (ADR-010, Scenario M8)."""

from __future__ import annotations

from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict

from control_plane.memory.contracts import MemoryEntry, MemoryStatus


class ValidityCheckResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    is_stale: bool
    reason: str | None = None


def evaluate_entry_validity(
    entry: MemoryEntry,
    *,
    current_repo: str | None = None,
    current_commit: str | None = None,
    changed_files: list[str] | None = None,
    now: datetime | None = None,
) -> ValidityCheckResult:
    check_time = now or datetime.now(UTC)

    if entry.status == MemoryStatus.STALE:
        return ValidityCheckResult(is_stale=True, reason="entry already marked STALE")

    if entry.validity.valid_until is not None and check_time > entry.validity.valid_until:
        return ValidityCheckResult(is_stale=True, reason="valid_until timestamp expired")

    if current_repo and entry.validity.repository != current_repo:
        return ValidityCheckResult(is_stale=False, reason=None)

    if current_commit and entry.validity.commit != current_commit:
        if entry.validity.files and changed_files:
            overlap = sorted(set(entry.validity.files) & set(changed_files))
            if overlap:
                return ValidityCheckResult(
                    is_stale=True,
                    reason=f"commit changed ({entry.validity.commit[:8]} -> {current_commit[:8]}) and referenced files modified: {overlap}",
                )
        return ValidityCheckResult(
            is_stale=True,
            reason=f"memory commit {entry.validity.commit[:8]} differs from current commit {current_commit[:8]}",
        )

    return ValidityCheckResult(is_stale=False, reason=None)
