"""Consolidated Acceptance Scenarios M1-M12 (Portable Memory & Resume) against live DBs."""

from __future__ import annotations

from pathlib import Path

from ulid import ULID

from control_plane.agents.supervisor import Supervisor
from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.context.context_builder import ContextComposer
from control_plane.domain import (
    AgentProfileName,
    ConflictStatus,
    RepositoryRef,
    TaskIdentity,
    TaskRequest,
    TaskState,
    WorkflowState,
)
from control_plane.memory.contracts import (
    EvidenceRef,
    MemoryCandidate,
    MemoryQuery,
    MemoryStatus,
    RepositoryValidity,
)
from control_plane.memory.manager import MemoryManager
from control_plane.memory.providers.neo4j_graph import Neo4jMemoryProvider
from control_plane.observability.events import make_event
from control_plane.persistence.postgres_state import PostgresStateStore
from control_plane.retrieval.retrieval_api import RetrievalAPI, RetrievalRequest
from control_plane.runtimes.adapters import AntigravityRuntime
from control_plane.runtimes.session_metadata import SessionRecord
from tests.scenarios.conftest import init_synthetic_repo


def _seed_paused_task(
    pg: PostgresStateStore,
    sup: Supervisor,
    repo: Path,
    commit: str,
    task_id: str,
    *,
    register_session: str | None = None,
    runtime_id: str = "antigravity",
) -> None:
    req = TaskRequest(
        objective=f"Task {task_id}",
        repository_ref=RepositoryRef(repo_name=repo.name, repo_path=str(repo), commit_sha=commit),
    )
    st = TaskState(
        identity=TaskIdentity(task_id=task_id, correlation_id=f"c-{task_id}", version=1),
        request=req,
    )
    e1 = make_event(task_id=task_id, correlation_id=st.identity.correlation_id, event_type="TASK_RECEIVED", actor="supervisor", state_version=1)
    st.audit.events.append(e1)
    pg.create_task(writer_id="supervisor", initial_state=st, events=[e1])
    sup._topology_sync.sync_repository(repo, repo_name=repo.name)

    st = sup._transition(
        st,
        target_state=WorkflowState.PLANNED,
        event_type="TASK_PLANNED",
        payload={},
        mutate=lambda s: sup._set_plan(s, f"agent/task-{task_id}"),
        checkpoint_next_profile=AgentProfileName.DEVELOPER,
    )
    if register_session:
        sup.session_registry.register(
            SessionRecord(runtime_id=runtime_id, session_id=register_session, task_id=task_id, profile="developer")
        )
    sup._transition(
        st,
        target_state=WorkflowState.IMPLEMENTING,
        event_type="DEVELOPER_DISPATCHED",
        payload={},
        mutate=lambda s: (
            setattr(s.runtime_invocation, "runtime_id", runtime_id),
            setattr(s.runtime_invocation, "runtime_session_id", register_session or "missing-sess"),
        ),
    )
    sup.pause_task(task_id, next_profile=AgentProfileName.DEVELOPER)


async def test_m01_m02_m03_m11_warm_cold_cross_runtime_and_anti_lock_in(
    clean_postgres: PostgresStateStore,
    clean_neo4j,
    minio_store: MinioArtifactStore,
    tmp_path: Path,
) -> None:
    provider = Neo4jMemoryProvider(clean_neo4j)
    ag = AntigravityRuntime(sdk_available=True)
    sup = Supervisor(
        pg_store=clean_postgres,
        neo4j_provider=provider,
        retrieval_api=RetrievalAPI(clean_neo4j, provider),
        artifact_store=minio_store,
        external_runtimes={"antigravity": ag},
    )

    # M1: Warm resume using opaque session ID; no full ContextPack replay
    r1 = tmp_path / "m01"
    c1 = init_synthetic_repo(r1)
    _seed_paused_task(clean_postgres, sup, r1, c1, "scen-m01", register_session="ag-sess-m01")
    res_m1 = await sup.resume_task(
        "scen-m01",
        planned_edits={"src/svc/math_api.py": "def add(a: int, b: int) -> int:\n    return a + b\n\ndef m1() -> int:\n    return 1\n"},
        prefer_warm=True,
    )
    assert res_m1.execution.current_state == WorkflowState.APPROVED
    assert any(h["resume_mode"] == "warm" and h["replayed_full_context"] is False for h in ag.invocation_history)

    # M2: Session missing after pause -> Cold resume from PG checkpoint + artifacts
    r2 = tmp_path / "m02"
    c2 = init_synthetic_repo(r2)
    _seed_paused_task(clean_postgres, sup, r2, c2, "scen-m02", register_session=None)
    res_m2 = await sup.resume_task(
        "scen-m02",
        planned_edits={"src/svc/math_api.py": "def add(a: int, b: int) -> int:\n    return a + b\n\ndef m2() -> int:\n    return 2\n"},
    )
    assert res_m2.execution.current_state == WorkflowState.APPROVED
    assert any(h["resume_mode"] == "cold" and h["replayed_full_context"] is True for h in ag.invocation_history)

    # M3 & M11: Delete ALL vendor sessions and disable vendor runtime -> Cross-Runtime/Cold resume via ADK Native
    sup.session_registry.delete_all_vendor_sessions()
    sup_native = Supervisor(
        pg_store=clean_postgres,
        neo4j_provider=provider,
        retrieval_api=RetrievalAPI(clean_neo4j, provider),
        artifact_store=minio_store,
        external_runtimes={},
    )
    r3 = tmp_path / "m03"
    c3 = init_synthetic_repo(r3)
    _seed_paused_task(clean_postgres, sup, r3, c3, "scen-m03", register_session="deleted-sess")
    sup.session_registry.delete_all_vendor_sessions()
    res_m3 = await sup_native.resume_task(
        "scen-m03",
        planned_edits={"src/svc/math_api.py": "def add(a: int, b: int) -> int:\n    return a + b\n\ndef m3() -> int:\n    return 3\n"},
    )
    assert res_m3.execution.current_state == WorkflowState.APPROVED
    assert any(
        e.event_type == "TASK_RESUMED_AND_IMPLEMENTED" and e.payload.get("resume_mode") == "cross_runtime"
        for e in clean_postgres.get_events("scen-m03")
    )


async def test_m04_m05_m09_m12_compaction_90k_vendor_memory_and_role_boundary(
    clean_postgres: PostgresStateStore,
    clean_neo4j,
    minio_store: MinioArtifactStore,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "m04"
    commit = init_synthetic_repo(repo)
    provider = Neo4jMemoryProvider(clean_neo4j)

    # M4 (runtime compacts own session), M5 (90K token Developer session), M9 (vendor memory unavailable)
    # M12 (same vendor runtime Antigravity used for both Developer and QA -> distinct sessions & fresh ContextPack)
    ag = AntigravityRuntime(
        sdk_available=True,
        simulate_compactions=2,
        reported_context_tokens=90000,
        vendor_memory_available=False,
    )
    sup = Supervisor(
        pg_store=clean_postgres,
        neo4j_provider=provider,
        retrieval_api=RetrievalAPI(clean_neo4j, provider),
        artifact_store=minio_store,
        external_runtimes={"antigravity": ag},
    )
    res = await sup.run_to_approval(
        TaskRequest(objective="M4/M5/M9/M12 verify", repository_ref=RepositoryRef(repo_name="m04", repo_path=str(repo), commit_sha=commit)),
        task_id="scen-m04",
        planned_edits={"src/svc/math_api.py": "def add(a: int, b: int) -> int:\n    return a + b\n\ndef m4() -> int:\n    return 4\n"},
    )
    assert res.execution.current_state == WorkflowState.APPROVED
    assert res.runtime_invocation.runtime_compactions >= 2
    assert res.runtime_invocation.context_tokens_reported == 90000
    assert clean_postgres.get_latest_checkpoint("scen-m04") is not None

    # Verify M5 & M12: QA invocation got compact ContextPack (<= 32K) and distinct session ID from Developer
    dev_inv = [h for h in ag.invocation_history if h["profile"] == "developer"][0]
    qa_pack = ContextComposer().compose(task_state=res, target_profile=AgentProfileName.QA)
    assert qa_pack.estimated_tokens <= 32000
    assert "raw_transcript" not in qa_pack.extra
    assert dev_inv["session_id"] != res.runtime_invocation.runtime_session_id


def test_m06_m07_m08_m10_memory_governance_staleness_and_conflicts(
    clean_neo4j,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "m_gov"
    c1 = init_synthetic_repo(repo)
    provider = Neo4jMemoryProvider(clean_neo4j)
    mgr = MemoryManager(provider)
    ev = EvidenceRef(evidence_id=f"ev-{ULID()}", uri="s3://b/qa.log", sha256="a" * 64, summary="qa log")

    # M6: Unsupported claim without evidence -> rejected
    r_m6 = mgr.submit_candidate(
        MemoryCandidate(
            candidate_id="m6",
            statement="Speculative suspicion with no evidence",
            producer_profile="developer",
            runtime_id="adk_native",
            task_id="t-m6",
            evidence_refs=[],
            repository_validity=RepositoryValidity(repository="m_gov", commit=c1),
        ),
        task_id="t-m6",
    )
    assert r_m6.written is False
    assert r_m6.status == MemoryStatus.REJECTED

    # M7: QA-confirmed evidence promotes to ACTIVE
    r_m7 = mgr.submit_candidate(
        MemoryCandidate(
            candidate_id="m7",
            statement="Pure functions in math_api require unit tests",
            producer_profile="qa",
            runtime_id="adk_native",
            task_id="t-m7",
            evidence_refs=[ev],
            repository_validity=RepositoryValidity(repository="m_gov", commit=c1, files=["src/svc/math_api.py"]),
            confidence=0.92,
        ),
        task_id="t-m7",
        qa_confirmed=True,
        activate=True,
    )
    assert r_m7.status == MemoryStatus.ACTIVE

    # M8: Different current commit flags retrieved hit as stale
    api = RetrievalAPI(clean_neo4j, provider)
    resp_m8 = api.retrieve(
        RetrievalRequest(
            query=MemoryQuery(
                query_text="Pure functions math_api unit tests",
                repository="m_gov",
                current_commit="different-commit-sha",
                changed_files=["src/svc/math_api.py"],
            )
        )
    )
    assert len(resp_m8.hits) >= 1
    assert resp_m8.hits[0].is_stale is True

    # M10: Conflicting entry retained with CONTRADICTED_BY
    r_m10 = mgr.submit_candidate(
        MemoryCandidate(
            candidate_id="m10",
            statement="Allow side effects in math_api helpers",
            producer_profile="qa",
            runtime_id="adk_native",
            task_id="t-m10",
            evidence_refs=[ev],
            repository_validity=RepositoryValidity(repository="m_gov", commit=c1),
            confidence=0.85,
            conflicts_with=[r_m7.memory_id],
        ),
        task_id="t-m10",
        qa_confirmed=True,
        activate=True,
    )
    assert provider.get_by_id(r_m7.memory_id).conflict_status == ConflictStatus.CONTRADICTORY
    assert provider.get_by_id(r_m10.memory_id).conflict_status == ConflictStatus.CONTRADICTORY
