"""Consolidated V1-V6, Cross-Org Negative Authorization, Outbox Retry/DLQ, Backup/Restore & GeminiEmbedding2 Tests."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from ulid import ULID

from control_plane.domain import (
    AbstractContract,
    BindingSlotKind,
    BindingValidationError,
    Capability,
    ConcreteBinding,
    LocalBindingManifest,
    NodeLabel,
    PolicyViolationError,
    RepositoryRef,
    RequiredBindingSlot,
    ScopeLevel,
    TaskIdentity,
    TaskRequest,
    TaskState,
    WorkflowState,
    WorkspaceSecurityError,
    build_urn,
)
from control_plane.memory.contracts import (
    EvidenceRef,
    MemoryCandidate,
    MemoryEntry,
    MemoryProvenance,
    MemoryQuery,
    MemoryStatus,
    MemoryType,
    RepositoryValidity,
)
from control_plane.memory.ingestion_worker import KnowledgeIngestionWorker
from control_plane.memory.manager import MemoryManager
from control_plane.memory.providers.neo4j_graph import (
    GeminiEmbeddingProvider,
    Neo4jMemoryProvider,
)
from control_plane.memory.providers.schema import apply_neo4j_schema
from control_plane.memory.topology_sync import TopologySyncWorker
from control_plane.persistence.outbox import build_outbox_record
from control_plane.persistence.postgres_state import PostgresStateStore
from control_plane.retrieval.overlay_simulator import ScenarioDelta
from control_plane.retrieval.retrieval_api import RetrievalAPI, RetrievalRequest
from control_plane.tools.policy import Neo4jPolicyRule, ToolPolicyEngine
from control_plane.tools.workspace import LocalBranchWorkspace
from tests.scenarios.conftest import init_synthetic_repo


def test_v1_outbox_atomicity_retry_and_dead_letter_reconciliation(
    clean_postgres: PostgresStateStore,
    clean_neo4j,
) -> None:
    provider = Neo4jMemoryProvider(clean_neo4j)
    worker = KnowledgeIngestionWorker(clean_postgres, provider, max_attempts=3)

    tid = f"t-{ULID()}"
    st = TaskState(
        identity=TaskIdentity(task_id=tid, correlation_id=f"c-{tid}", version=1),
        request=TaskRequest(objective="V1 outbox", repository_ref=RepositoryRef(repo_name="r", repo_path="/tmp/r")),
    )
    clean_postgres.create_task(writer_id="supervisor", initial_state=st)

    # Valid event -> applied once, replay deduped
    rec_ok = build_outbox_record(
        topic="task.planned",
        aggregate_type="Task",
        aggregate_id=tid,
        idempotency_key=f"v1:ok:{tid}",
        payload={"task_id": tid, "state": "PLANNED"},
    )
    # Invalid payload causing failure on memory.entry.upserted -> retries up to max_attempts=3 then FAILED
    rec_bad = build_outbox_record(
        topic="memory.entry.upserted",
        aggregate_type="Lesson",
        aggregate_id="bad-id",
        idempotency_key=f"v1:bad:{tid}",
        payload={"entry": {"invalid": True}},
    )
    st2 = st.model_copy(deep=True)
    st2.identity.version = 2
    st2.execution.current_state = WorkflowState.PLANNED
    clean_postgres.commit_state_transition(
        writer_id="supervisor",
        expected_version=1,
        new_state=st2,
        outbox_records=[rec_ok, rec_bad],
    )

    r1 = worker.process_pending_batch()
    assert r1["applied"] == 1
    assert r1["retryable"] == 1
    assert r1["dead_lettered"] == 0

    r2 = worker.process_pending_batch()
    assert r2["retryable"] == 1
    assert r2["dead_lettered"] == 0

    r3 = worker.process_pending_batch()
    assert r3["dead_lettered"] == 1
    assert len(clean_postgres.fetch_pending_outbox()) == 0

    # Replay valid idempotency_key -> zero duplicate Neo4j nodes
    assert provider.apply_outbox_event_idempotent(
        idempotency_key=f"v1:ok:{tid}",
        topic="task.planned",
        payload={"task_id": tid, "state": "PLANNED"},
    ) is False


def test_v2_v3_v4_topology_overlay_and_binding_gate(clean_neo4j, tmp_path: Path) -> None:
    repo = tmp_path / "v234"
    commit = init_synthetic_repo(repo)
    provider = Neo4jMemoryProvider(clean_neo4j)

    # V2: Topology Sync
    summary = TopologySyncWorker(provider).sync_repository(repo, repo_name="v234")
    assert "svc" in summary.components
    assert "add" in summary.interfaces

    # V3: Ephemeral Graph Overlay (What-If) without mutating Neo4j
    with clean_neo4j.session() as session:
        before = session.run("MATCH (n) RETURN count(n) AS c").single()["c"]
    api = RetrievalAPI(clean_neo4j, provider)
    resp = api.retrieve(
        RetrievalRequest(
            query=MemoryQuery(query_text="add math_api", repository="v234"),
            scenario_delta=ScenarioDelta(changed_files=["src/svc/math_api.py"], modified_symbols=["add"]),
        )
    )
    with clean_neo4j.session() as session:
        after = session.run("MATCH (n) RETURN count(n) AS c").single()["c"]
    assert before == after
    assert any(i.impact_tag == "SIMULATED_IMPACT" for i in resp.simulated_impacts)

    # V4: Install-Time Binding Gate blocks unresolved Rule
    mgr = MemoryManager(provider)
    ev = EvidenceRef(evidence_id=f"ev-{ULID()}", uri="s3://b/e", sha256="f" * 64, summary="proof")
    unbound = MemoryCandidate(
        candidate_id="unbound-rule",
        statement="Must verify target interface",
        type=MemoryType.RULE,
        producer_profile="qa",
        runtime_id="adk_native",
        task_id="t-v4",
        evidence_refs=[ev],
        repository_validity=RepositoryValidity(repository="v234", commit=commit),
        confidence=0.95,
        abstract_contract=AbstractContract(
            statement="Verify interface",
            required_bindings=[RequiredBindingSlot(slot_name="iface", kind=BindingSlotKind.NEO4J_ENTITY, expected_label=NodeLabel.INTERFACE)],
        ),
        local_binding_manifest=LocalBindingManifest(
            manifest_id="bm-1",
            bindings={
                "iface": ConcreteBinding(
                    slot_name="iface",
                    kind=BindingSlotKind.NEO4J_ENTITY,
                    target_urn=build_urn(org="default-org", domain="software-engineering", team="core-platform", entity_type="interface", natural_key="missing"),
                )
            },
        ),
    )
    with pytest.raises(BindingValidationError):
        mgr.submit_candidate(unbound, task_id="t-v4", qa_confirmed=True, activate=True)


def test_v5_v6_policy_ceiling_and_sequential_branch_isolation(tmp_path: Path) -> None:
    # V5: YAML Hard Ceiling > Neo4j
    engine = ToolPolicyEngine({"hard_ceiling": {"denied_capabilities": ["deployment"], "denied_tools": []}})
    with pytest.raises(PolicyViolationError):
        engine.resolve_denied_capabilities(
            [Neo4jPolicyRule(policy_id="p1", allowed_capabilities=[Capability.DEPLOYMENT])]
        )

    # V6: Sequential tasks on same repo branch independently from main (never from previous task branch!)
    repo = tmp_path / "v6-seq"
    main_sha = init_synthetic_repo(repo)
    ws1 = LocalBranchWorkspace(repo, task_id="seq1", base_branch="main")
    ws1.write_text("file1.txt", "task1\n")
    ws1.git_commit("task1 commit")

    ws2 = LocalBranchWorkspace(repo, task_id="seq2", base_branch="main")
    assert "file1.txt" not in ws2.list_files(".")
    assert subprocess.check_output(["git", "rev-parse", "main"], cwd=repo, text=True).strip() == main_sha

    with pytest.raises(WorkspaceSecurityError):
        ws2.resolve_path("../escape.txt")


def test_cross_org_negative_authorization_in_neo4j(clean_neo4j, tmp_path: Path) -> None:
    repo_a = tmp_path / "repo-alpha"
    repo_b = tmp_path / "repo-beta"
    ca = init_synthetic_repo(repo_a)
    cb = init_synthetic_repo(repo_b)

    prov_a = Neo4jMemoryProvider(clean_neo4j, org="org-alpha")
    prov_b = Neo4jMemoryProvider(clean_neo4j, org="org-beta")
    TopologySyncWorker(prov_a).sync_repository(repo_a, org="org-alpha", repo_name="shared-name")
    TopologySyncWorker(prov_b).sync_repository(repo_b, org="org-beta", repo_name="shared-name")

    ev = EvidenceRef(evidence_id=f"ev-{ULID()}", uri="s3://b/e", sha256="b" * 64, summary="proof")
    prov_a.store(
        MemoryEntry(
            memory_id=build_urn(org="org-alpha", domain="eng", team="t1", entity_type="lesson", natural_key="alpha-secret"),
            scope_type=ScopeLevel.L1_TEAM,
            scope_id="team-a",
            type=MemoryType.LESSON,
            name="Alpha Secret Lesson",
            statement="Alpha secret token rotation rule for math_api",
            summary="Alpha lesson",
            provenance=MemoryProvenance(agent_profile="qa", runtime_id="adk_native", task_id="ta"),
            evidence_refs=[ev],
            validity=RepositoryValidity(repository="shared-name", commit=ca, files=["src/svc/math_api.py"]),
            status=MemoryStatus.ACTIVE,
        )
    )
    prov_b.store(
        MemoryEntry(
            memory_id=build_urn(org="org-beta", domain="eng", team="t2", entity_type="rule", natural_key="beta-secret"),
            scope_type=ScopeLevel.L1_TEAM,
            scope_id="team-b",
            type=MemoryType.RULE,
            name="Beta Secret Rule",
            statement="Beta confidential rule for math_api",
            summary="Beta rule",
            provenance=MemoryProvenance(agent_profile="qa", runtime_id="adk_native", task_id="tb"),
            evidence_refs=[ev],
            validity=RepositoryValidity(repository="shared-name", commit=cb, files=["src/svc/math_api.py"]),
            status=MemoryStatus.ACTIVE,
        )
    )

    api = RetrievalAPI(clean_neo4j, prov_a)
    res_alpha = api.retrieve(
        RetrievalRequest(
            query=MemoryQuery(
                query_text="secret rule math_api confidential",
                org="org-alpha",
                repository="shared-name",
                allowed_scopes=[ScopeLevel.L0_EXECUTION, ScopeLevel.L1_TEAM],
            ),
            scenario_delta=ScenarioDelta(changed_files=["src/svc/math_api.py"]),
        )
    )
    returned_ids = [h.entry.memory_id for h in res_alpha.hits]
    assert all(":org-alpha:" in mid for mid in returned_ids)
    assert all(":org-beta:" not in mid for mid in returned_ids)
    assert all(":org-beta:" not in i.urn for i in res_alpha.simulated_impacts)


def test_backup_restore_golden_retrieval(clean_postgres: PostgresStateStore, clean_neo4j) -> None:
    provider = Neo4jMemoryProvider(clean_neo4j, org="golden-org")
    ev = EvidenceRef(evidence_id=f"ev-{ULID()}", uri="s3://b/golden.log", sha256="c" * 64, summary="golden proof")
    urn = build_urn(org="golden-org", domain="eng", team="core", entity_type="lesson", natural_key="golden-1")
    provider.store(
        MemoryEntry(
            memory_id=urn,
            scope_type=ScopeLevel.L1_TEAM,
            scope_id="repo:golden",
            type=MemoryType.LESSON,
            name="Golden Lesson",
            statement="Always verify backup and restore against golden retrieval queries",
            summary="Backup restore verification",
            provenance=MemoryProvenance(agent_profile="qa", runtime_id="adk_native", task_id="tg"),
            evidence_refs=[ev],
            validity=RepositoryValidity(repository="golden", commit="deadbeef"),
            status=MemoryStatus.ACTIVE,
        )
    )

    api = RetrievalAPI(clean_neo4j, provider)
    golden_req = RetrievalRequest(
        query=MemoryQuery(query_text="backup restore golden retrieval", org="golden-org", repository="golden")
    )
    before_hits = api.retrieve(golden_req).hits
    assert len(before_hits) == 1

    # Export snapshot, wipe Neo4j completely, restore, and re-run golden retrieval
    snapshot = provider.export_knowledge_snapshot(org="golden-org")
    with clean_neo4j.session() as session:
        session.run("MATCH (n) DETACH DELETE n").consume()
    assert api.retrieve(golden_req).hits == []

    restored_count = provider.restore_knowledge_snapshot(snapshot)
    assert restored_count == 1
    after_hits = api.retrieve(golden_req).hits
    assert len(after_hits) == 1
    assert after_hits[0].entry.memory_id == before_hits[0].entry.memory_id
    assert after_hits[0].provenance_refs == before_hits[0].provenance_refs


def test_gemini_embedding_2_provider_contract_and_schema(clean_neo4j) -> None:
    captured: list[tuple[str, str, int]] = []

    class _FakeModels:
        def embed_content(self, *, model: str, contents: str, config) -> SimpleNamespace:
            captured.append((model, contents, config.output_dimensionality))
            return SimpleNamespace(embeddings=[SimpleNamespace(values=[0.1] * config.output_dimensionality)])

    fake_client = SimpleNamespace(models=_FakeModels())
    embedder = GeminiEmbeddingProvider(model_name="gemini-embedding-2", dimensions=768, client=fake_client)
    vec = embedder.embed("Verify checkout pricing calculation")
    assert len(vec) == 768
    assert captured[0] == ("gemini-embedding-2", "Verify checkout pricing calculation", 768)

    # Confirm schema runner supports custom vector dimensions cleanly
    apply_neo4j_schema(clean_neo4j, vector_dimensions=64)
