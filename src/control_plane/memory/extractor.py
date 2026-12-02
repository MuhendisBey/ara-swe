"""Execution trace -> MemoryCandidate[] extractor (ADR-010, strips raw transcripts)."""

from __future__ import annotations

from ulid import ULID

from control_plane.domain.urns import ScopeLevel
from control_plane.memory.contracts import (
    EvidenceRef,
    MemoryCandidate,
    MemoryType,
    RepositoryValidity,
)
from control_plane.runtimes.contracts import AgentResult


class RuntimeMemoryExtractor:
    """Extracts structured, evidence-linked MemoryCandidates from verified AgentResults."""

    def extract(
        self,
        *,
        result: AgentResult,
        repository: str,
        branch: str,
        commit: str,
        raw_claims: list[dict[str, str]] | None = None,
    ) -> list[MemoryCandidate]:
        candidates: list[MemoryCandidate] = []
        evidence_refs = [EvidenceRef.from_artifact(ref) for ref in result.artifact_refs]
        validity = RepositoryValidity(
            repository=repository,
            branch=branch,
            commit=commit,
            files=list(result.changed_files),
            symbols=list(result.modified_symbols),
        )

        # Include any structured memory candidates directly emitted by the runtime (never raw transcripts)
        candidates.extend(result.memory_candidates)

        for claim in raw_claims or []:
            statement = claim.get("statement", "").strip()
            if not statement:
                continue
            has_evidence = bool(evidence_refs) and claim.get("has_evidence", "true").lower() == "true"
            candidates.append(
                MemoryCandidate(
                    candidate_id=f"cand-{ULID()}",
                    statement=statement,
                    summary=claim.get("summary", statement[:120]),
                    type=MemoryType(claim.get("type", MemoryType.LESSON.value)),
                    proposed_scope=ScopeLevel(claim.get("scope", ScopeLevel.L1_TEAM.value)),
                    scope_id=f"repo:{repository}",
                    producer_profile=result.profile.value,
                    runtime_id=result.runtime_id,
                    source_session_id=result.runtime_session_id,
                    task_id=result.invocation_id,
                    evidence_refs=evidence_refs if has_evidence else [],
                    repository_validity=validity,
                    confidence=0.8 if has_evidence else 0.25,
                    required_validation=["evidence_check", "binding_gate"],
                )
            )
        return candidates
