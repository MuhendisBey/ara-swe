"""Memory governance & promotion policy (ADR-010, ADR-012, Scenarios M6, M7, M10)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from control_plane.domain.urns import (
    Classification,
    ConflictStatus,
    ScopeLevel,
    Shareability,
)
from control_plane.memory.contracts import MemoryCandidate, MemoryStatus


class PolicyDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    accepted: bool
    target_status: MemoryStatus
    shareability: Shareability
    classification: Classification
    reason: str


class MemoryPolicy:
    """Enforces evidence validation, deny_unvalidated_lessons, and shareability defaults."""

    def __init__(self, *, deny_unvalidated_lessons: bool = True, min_confidence: float = 0.6) -> None:
        self.deny_unvalidated_lessons = deny_unvalidated_lessons
        self.min_confidence = min_confidence

    def evaluate_candidate(
        self,
        candidate: MemoryCandidate,
        *,
        qa_confirmed: bool = False,
    ) -> PolicyDecision:
        if not candidate.evidence_refs:
            return PolicyDecision(
                accepted=False,
                target_status=MemoryStatus.REJECTED,
                shareability=Shareability.LOCAL_ONLY,
                classification=Classification.INTERNAL,
                reason="Rejected unsupported claim without verifiable EvidenceRef (M6)",
            )

        if candidate.confidence < self.min_confidence and not qa_confirmed:
            return PolicyDecision(
                accepted=True,
                target_status=MemoryStatus.CANDIDATE,
                shareability=Shareability.LOCAL_ONLY,
                classification=Classification.INTERNAL,
                reason="Low-confidence candidate retained as unvalidated CANDIDATE",
            )

        if qa_confirmed:
            shareability = (
                Shareability.CANDIDATE_SHAREABLE
                if candidate.proposed_scope in {ScopeLevel.L1_TEAM, ScopeLevel.L2_DOMAIN}
                else Shareability.LOCAL_ONLY
            )
            return PolicyDecision(
                accepted=True,
                target_status=MemoryStatus.VALIDATED,
                shareability=shareability,
                classification=Classification.INTERNAL,
                reason="QA-confirmed with verifiable evidence; eligible for VALIDATED/ACTIVE",
            )

        return PolicyDecision(
            accepted=True,
            target_status=MemoryStatus.CORROBORATED,
            shareability=Shareability.LOCAL_ONLY,
            classification=Classification.INTERNAL,
            reason="Corroborated by artifact evidence; awaiting QA confirmation",
        )

    @staticmethod
    def resolve_conflict_status(has_conflicts: bool) -> ConflictStatus:
        return ConflictStatus.CONTRADICTORY if has_conflicts else ConflictStatus.CONSISTENT
