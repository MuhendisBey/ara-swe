"""Unit tests for Increment I1: Memory extraction, policy governance, and staleness detection."""

from __future__ import annotations

from control_plane.domain import (
    AgentProfileName,
    ArtifactRef,
    ConflictStatus,
    ScopeLevel,
    Verdict,
)
from control_plane.memory.contracts import (
    EvidenceRef,
    MemoryEntry,
    MemoryProvenance,
    MemoryStatus,
    MemoryType,
    RepositoryValidity,
)
from control_plane.memory.extractor import RuntimeMemoryExtractor
from control_plane.memory.policy import MemoryPolicy
from control_plane.memory.validity import evaluate_entry_validity
from control_plane.runtimes.contracts import AgentResult


def _sample_artifact() -> ArtifactRef:
    return ArtifactRef(
        artifact_id="art-1",
        uri="s3://control-plane-artifacts/tasks/t1/pytest.log",
        sha256="a" * 64,
        size_bytes=128,
        summary="pytest passed",
    )


def test_extractor_and_policy_reject_unsupported_claim_m6() -> None:
    art = _sample_artifact()
    result = AgentResult(
        invocation_id="inv-1",
        runtime_id="adk_native",
        profile=AgentProfileName.DEVELOPER,
        summary="Completed code edit",
        verdict=Verdict.PASS,
        changed_files=["src/calc.py"],
        artifact_refs=[art],
    )
    extractor = RuntimeMemoryExtractor()
    candidates = extractor.extract(
        result=result,
        repository="calc-repo",
        branch="agent/task-1",
        commit="abc1234",
        raw_claims=[
            {"statement": "I guess maybe thread pool leaks", "has_evidence": "false"},
            {"statement": "Use decimal rounding in calc.add_money", "has_evidence": "true"},
        ],
    )
    assert len(candidates) == 2

    policy = MemoryPolicy(deny_unvalidated_lessons=True)
    unsupported_decision = policy.evaluate_candidate(candidates[0], qa_confirmed=False)
    assert unsupported_decision.accepted is False
    assert unsupported_decision.target_status == MemoryStatus.REJECTED

    qa_decision = policy.evaluate_candidate(candidates[1], qa_confirmed=True)
    assert qa_decision.accepted is True
    assert qa_decision.target_status == MemoryStatus.VALIDATED


def test_validity_detects_commit_mismatch_m8() -> None:
    entry = MemoryEntry(
        memory_id="urn:kfabric:acme:eng:core:lesson:01ARZ3NDEKTSV4RRFFQ69G5FAV",
        scope_type=ScopeLevel.L1_TEAM,
        scope_id="repo:calc",
        type=MemoryType.LESSON,
        statement="Always normalize inputs",
        summary="Normalize inputs",
        provenance=MemoryProvenance(
            agent_profile="qa",
            runtime_id="adk_native",
            task_id="t1",
        ),
        evidence_refs=[EvidenceRef.from_artifact(_sample_artifact())],
        validity=RepositoryValidity(
            repository="calc",
            commit="11111111",
            files=["src/calc.py"],
        ),
        status=MemoryStatus.ACTIVE,
        conflict_status=ConflictStatus.CONSISTENT,
    )
    res_same = evaluate_entry_validity(entry, current_repo="calc", current_commit="11111111")
    assert res_same.is_stale is False

    res_stale = evaluate_entry_validity(
        entry,
        current_repo="calc",
        current_commit="22222222",
        changed_files=["src/calc.py"],
    )
    assert res_stale.is_stale is True
    assert "src/calc.py" in (res_stale.reason or "")
