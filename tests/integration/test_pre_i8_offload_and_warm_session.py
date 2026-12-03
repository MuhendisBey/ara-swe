"""Integration tests for Pre-I8 fixes: >4KB git_diff offloading, shared ADK Warm session, and qa_fail persistence."""

from __future__ import annotations

from pathlib import Path

from control_plane.agents.supervisor import Supervisor
from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.domain import (
    AgentProfileName,
    RepositoryRef,
    ResumeMode,
    TaskRequest,
    Verdict,
    WorkflowState,
)
from control_plane.memory.providers.neo4j_graph import Neo4jMemoryProvider
from control_plane.persistence.postgres_state import PostgresStateStore
from control_plane.retrieval.retrieval_api import RetrievalAPI
from control_plane.tools.contracts import ToolExecutionContext
from control_plane.tools.policy import ToolPolicyEngine
from control_plane.tools.providers.git_tools import GitToolProvider
from control_plane.tools.registry import ToolRegistry
from control_plane.tools.workspace import LocalBranchWorkspace
from tests.scenarios.conftest import init_synthetic_repo


def _make_sup(
    pg: PostgresStateStore,
    neo4j_drv,
    minio: MinioArtifactStore,
) -> Supervisor:
    provider = Neo4jMemoryProvider(neo4j_drv)
    return Supervisor(
        pg_store=pg,
        neo4j_provider=provider,
        retrieval_api=RetrievalAPI(neo4j_drv, provider),
        artifact_store=minio,
    )


async def test_large_git_diff_offload_preserves_has_changes_and_approves(
    clean_postgres: PostgresStateStore,
    clean_neo4j,
    minio_store: MinioArtifactStore,
    tmp_path: Path,
) -> None:
    # 1. Direct ToolRegistry test with >4KB git_diff
    direct_repo = tmp_path / "direct_diff"
    init_synthetic_repo(direct_repo)
    ws = LocalBranchWorkspace(direct_repo, task_id="prei8-diff", base_branch="main")
    large_body = "\n".join(f"def fn_{i}() -> int:\n    return {i}" for i in range(180)) + "\n"
    ws.write_text("src/svc/large_mod.py", large_body)
    ws.git_commit("add large module")

    reg = ToolRegistry(ToolPolicyEngine(), artifact_store=minio_store, large_output_threshold_bytes=4096)
    reg.register_provider(GitToolProvider(ws, minio_store))
    diff_res = reg.execute(
        "git_diff",
        {"base_ref": None},
        ToolExecutionContext(
            task_id="prei8-diff",
            correlation_id="corr-prei8-diff",
            actor_profile=AgentProfileName.REVIEWER,
            idempotency_key="prei8-diff:1",
            workspace_branch=ws.branch_name,
        ),
    )
    assert diff_res.structured.get("offloaded") is True
    assert diff_res.structured.get("has_changes") is True
    assert len(diff_res.artifact_refs) >= 2  # git_diff.patch + tool_git_diff_output.json

    # 2. Full Supervisor lifecycle on >5KB patch reaches APPROVED without false Reviewer rejection
    sup_repo = tmp_path / "sup_diff"
    commit = init_synthetic_repo(sup_repo)
    sup = _make_sup(clean_postgres, clean_neo4j, minio_store)
    state = await sup.run_to_approval(
        TaskRequest(
            objective="Implement large >5KB module cleanly",
            repository_ref=RepositoryRef(repo_name="sup_diff", repo_path=str(sup_repo), commit_sha=commit),
        ),
        task_id="prei8-large-sup",
        planned_edits={
            "src/svc/large_feature.py": large_body,
            "tests/test_large_feature.py": "from svc.large_feature import fn_0, fn_179\n\ndef test_large():\n    assert fn_0() + fn_179() == 179\n",
        },
    )
    assert state.execution.current_state == WorkflowState.APPROVED
    assert state.review.decision == Verdict.APPROVE
    assert any("tool_git_diff_output" in ref.uri for ref in state.artifacts.refs)


async def test_shared_adk_session_service_persists_across_warm_resume(
    clean_postgres: PostgresStateStore,
    clean_neo4j,
    minio_store: MinioArtifactStore,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "warm_adk"
    commit = init_synthetic_repo(repo)
    sup = _make_sup(clean_postgres, clean_neo4j, minio_store)

    ws = LocalBranchWorkspace(repo, task_id="prei8-warm", base_branch="main")
    ws.write_text("src/svc/math_api.py", "def add(a: int, b: int) -> int:\n    return a + b\n")
    commit_sha = ws.git_commit("base impl")

    from control_plane.domain import InvocationBudget, TaskIdentity, TaskState
    from control_plane.observability.events import make_event
    from control_plane.runtimes.adk_native import ADKNativeRuntime
    from control_plane.runtimes.contracts import ContextPack

    st = TaskState(
        identity=TaskIdentity(task_id="prei8-warm", correlation_id="c-prei8-warm", version=1),
        request=TaskRequest(
            objective="Warm ADK session test",
            repository_ref=RepositoryRef(repo_name="warm_adk", repo_path=str(repo), commit_sha=commit),
        ),
    )
    e1 = make_event(task_id="prei8-warm", correlation_id="c-prei8-warm", event_type="TASK_RECEIVED", actor="supervisor", state_version=1)
    st.audit.events.append(e1)
    clean_postgres.create_task(writer_id="supervisor", initial_state=st, events=[e1])
    st = sup._transition(
        st,
        target_state=WorkflowState.PLANNED,
        event_type="TASK_PLANNED",
        payload={},
        mutate=lambda s: setattr(s.implementation, "branch_name", "agent/task-prei8-warm"),
        checkpoint_next_profile=AgentProfileName.DEVELOPER,
    )
    _, reg, _, _ = sup._build_runtime_infra(task_id="prei8-warm", repo_path=str(repo), base_branch="main")
    rt1 = ADKNativeRuntime(
        reg,
        session_registry=sup.session_registry,
        session_service=sup.adk_session_service,
    )
    first_res = await rt1.invoke(
        AgentProfileName.DEVELOPER,
        ContextPack(
            task_id="prei8-warm",
            correlation_id="c-prei8-warm",
            target_profile=AgentProfileName.DEVELOPER,
            workflow_state=WorkflowState.IMPLEMENTING,
            objective="Warm step 1",
            repository_path=str(repo),
            branch_name="agent/task-prei8-warm",
            extra={"planned_edits": {"src/svc/w1.py": "W = 1\n"}},
        ),
        InvocationBudget(max_tokens=16000, max_seconds=120, max_tool_calls=15),
    )
    st = sup._transition(
        st,
        target_state=WorkflowState.IMPLEMENTING,
        event_type="DEVELOPER_DISPATCHED",
        payload={"session_id": first_res.runtime_session_id, "commit": commit_sha},
        mutate=lambda s: setattr(s.runtime_invocation, "runtime_session_id", first_res.runtime_session_id),
    )
    sup.pause_task("prei8-warm", next_profile=AgentProfileName.DEVELOPER)

    resumed = await sup.resume_task(
        "prei8-warm",
        planned_edits={"src/svc/w2.py": "W2 = 2\n"},
        prefer_warm=True,
    )
    assert resumed.execution.current_state == WorkflowState.APPROVED
    assert resumed.runtime_invocation.resume_mode == ResumeMode.WARM

    # Verify the underlying ADK InMemorySessionService actually retains the session & events
    adk_session = await sup.adk_session_service.get_session(
        app_name="control_plane",
        user_id="supervisor",
        session_id=first_res.runtime_session_id,
    )
    assert adk_session is not None
    assert len(adk_session.events) >= 2


async def test_qa_fail_counter_persisted_in_postgres_state(
    clean_postgres: PostgresStateStore,
    clean_neo4j,
    minio_store: MinioArtifactStore,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "qa_fail_persist"
    commit = init_synthetic_repo(repo)
    sup = _make_sup(clean_postgres, clean_neo4j, minio_store)

    state = await sup.run_to_approval(
        TaskRequest(
            objective="Trigger QA failure without retry edits",
            repository_ref=RepositoryRef(repo_name="qa_fail_persist", repo_path=str(repo), commit_sha=commit),
        ),
        task_id="prei8-qafail",
        planned_edits={"src/svc/math_api.py": "def add(a: int, b: int) -> int:\n    return a + b\n"},
        qa_decisions=[{"force_verdict": "FAIL", "force_findings": [{"severity": "error", "summary": "Simulated regression"}]}],
    )
    assert state.execution.current_state == WorkflowState.QA_FAILED
    persisted = clean_postgres.get_task("prei8-qafail")
    assert persisted is not None
    assert persisted.execution.attempt_counters.get("qa_fail") == 1
