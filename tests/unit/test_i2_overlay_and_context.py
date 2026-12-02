"""Unit tests for Increment I2: Ephemeral Overlay Simulator, Reranker, and ContextComposer."""

from __future__ import annotations

from control_plane.config import ProfileConfig
from control_plane.context.context_builder import ContextComposer
from control_plane.domain import (
    AgentProfileName,
    ArtifactRef,
    Capability,
    ConflictStatus,
    FindingItem,
    RelationshipType,
    RepositoryRef,
    ScopeLevel,
    TaskIdentity,
    TaskRequest,
    TaskState,
    WorkflowState,
)
from control_plane.memory.contracts import (
    EvidenceRef,
    MemoryEntry,
    MemoryHit,
    MemoryProvenance,
    MemoryStatus,
    MemoryType,
    RepositoryValidity,
)
from control_plane.retrieval.overlay_simulator import (
    EphemeralOverlaySimulator,
    GraphEdgeSnapshot,
    GraphNodeSnapshot,
    ScenarioDelta,
    SubgraphSnapshot,
)
from control_plane.retrieval.reranker import rerank_hits
from control_plane.retrieval.retrieval_api import RetrievalResponse


def test_ephemeral_overlay_bounded_bfs_tags_simulated_impact() -> None:
    subgraph = SubgraphSnapshot(
        nodes={
            "urn:m1": GraphNodeSnapshot(urn="urn:m1", label="Module", name="math_ops", file_path="src/math_ops.py"),
            "urn:c1": GraphNodeSnapshot(urn="urn:c1", label="Component", name="calc"),
            "urn:t1": GraphNodeSnapshot(urn="urn:t1", label="Test", name="test_math_ops", file_path="tests/test_math_ops.py"),
            "urn:c2": GraphNodeSnapshot(urn="urn:c2", label="Component", name="billing"),
        },
        edges=[
            GraphEdgeSnapshot(from_urn="urn:c1", rel_type=RelationshipType.CONTAINS.value, to_urn="urn:m1"),
            GraphEdgeSnapshot(from_urn="urn:m1", rel_type=RelationshipType.TESTED_BY.value, to_urn="urn:t1"),
            GraphEdgeSnapshot(from_urn="urn:c2", rel_type=RelationshipType.DEPENDS_ON.value, to_urn="urn:c1"),
        ],
    )
    sim = EphemeralOverlaySimulator(max_depth=3, max_nodes=50, max_paths=100)
    impacts = sim.simulate(subgraph, ScenarioDelta(changed_files=["src/math_ops.py"]))

    impacted_urns = {i.urn for i in impacts}
    assert {"urn:c1", "urn:t1", "urn:c2"} <= impacted_urns
    assert all(i.impact_tag == "SIMULATED_IMPACT" for i in impacts)
    assert all(i.hop_distance <= 3 for i in impacts)


def test_reranker_penalizes_stale_and_contradictory_hits() -> None:
    ev = EvidenceRef(
        evidence_id="e1",
        uri="s3://b/e1",
        sha256="a" * 64,
        summary="qa proof",
    )
    fresh = MemoryHit(
        entry=MemoryEntry(
            memory_id="urn:kfabric:acme:eng:core:lesson:01ARZ3NDEKTSV4RRFFQ69G5FAV",
            scope_type=ScopeLevel.L1_TEAM,
            scope_id="repo:calc",
            type=MemoryType.LESSON,
            statement="Pure functions simplify testing",
            summary="Pure functions",
            provenance=MemoryProvenance(agent_profile="qa", runtime_id="adk_native", task_id="t1"),
            evidence_refs=[ev],
            validity=RepositoryValidity(repository="calc", commit="c1"),
            confidence=0.9,
            status=MemoryStatus.ACTIVE,
            conflict_status=ConflictStatus.CONSISTENT,
        ),
        score=0.8,
        authority_level="TEAM_LOCAL",
        source_scope=ScopeLevel.L1_TEAM,
        publisher_id="local-team-node",
        provenance_refs=[ev.uri],
        is_stale=False,
    )
    stale_conflict = MemoryHit(
        entry=fresh.entry.model_copy(
            update={
                "memory_id": "urn:kfabric:acme:eng:core:lesson:01ARZ3NDEKTSV4RRFFQ69G5FAW",
                "conflict_status": ConflictStatus.CONTRADICTORY,
            }
        ),
        score=0.95,
        authority_level="TEAM_LOCAL",
        source_scope=ScopeLevel.L1_TEAM,
        publisher_id="local-team-node",
        provenance_refs=[ev.uri],
        is_stale=True,
    )
    ranked = rerank_hits([stale_conflict, fresh], query_text="Pure functions testing", allowed_scopes=[ScopeLevel.L1_TEAM])
    assert ranked[0].entry.memory_id == fresh.entry.memory_id


def test_context_composer_compacts_to_budget_and_strips_raw_transcripts() -> None:
    art = ArtifactRef(
        artifact_id="art-1",
        uri="s3://bucket/qa.log",
        sha256="d" * 64,
        size_bytes=512,
        summary="QA report",
    )
    state = TaskState(
        identity=TaskIdentity(task_id="t-1", correlation_id="c-1", version=3),
        request=TaskRequest(
            objective="Fix rounding bug",
            acceptance_criteria=["pytest passes"],
            repository_ref=RepositoryRef(repo_name="calc", repo_path="/tmp/calc"),
        ),
    )
    state.execution.current_state = WorkflowState.QA_VALIDATING
    state.implementation.branch_name = "agent/task-t-1"
    state.implementation.changed_files = ["src/calc.py"]
    state.qa.findings = [FindingItem(finding_id="f1", severity="warning", summary="Edge case missing")]
    state.artifacts.add(art)

    # Create a large retrieval response that forces compaction under tight budget
    ev = EvidenceRef.from_artifact(art)
    hits = [
        MemoryHit(
            entry=MemoryEntry(
                memory_id=f"urn:kfabric:acme:eng:core:lesson:01ARZ3NDEKTSV4RRFFQ69G5FA{chr(65 + i)}",
                scope_type=ScopeLevel.L1_TEAM,
                scope_id="repo:calc",
                type=MemoryType.LESSON,
                statement=("Important rule " * 40),
                summary="Important rule",
                provenance=MemoryProvenance(agent_profile="qa", runtime_id="adk_native", task_id="t0"),
                evidence_refs=[ev],
                validity=RepositoryValidity(repository="calc", commit="c1"),
                status=MemoryStatus.ACTIVE,
            ),
            score=0.9 - i * 0.05,
            authority_level="TEAM_LOCAL",
            source_scope=ScopeLevel.L1_TEAM,
            publisher_id="local-team-node",
            provenance_refs=[ev.uri],
        )
        for i in range(6)
    ]

    tiny_cfg = ProfileConfig(
        profile=AgentProfileName.QA,
        required_capabilities=[Capability.UNIT_TEST],
        ordered_candidates=["adk_native"],
        context_token_budget=900,
    )
    pack = ContextComposer().compose(
        task_state=state,
        target_profile=AgentProfileName.QA,
        retrieval_response=RetrievalResponse(hits=hits),
        profile_config=tiny_cfg,
        extra={"conversation_history": "SHOULD BE STRIPPED", "safe_note": "ok"},
    )
    assert pack.compacted is True
    assert pack.estimated_tokens <= tiny_cfg.context_token_budget
    assert "conversation_history" not in pack.extra
    assert pack.extra["safe_note"] == "ok"
    assert len(pack.unresolved_findings) == 1
    assert len(pack.artifact_refs) == 1
