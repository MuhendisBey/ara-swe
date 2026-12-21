"""Consolidated Acceptance Scenarios S1-S15 against live PostgreSQL, Neo4j, and MinIO."""

from __future__ import annotations

from pathlib import Path

import pytest

from control_plane.agents.supervisor import Supervisor
from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.config import load_profile_config
from control_plane.domain import (
    AgentProfileName,
    CapabilityUnavailableError,
    DelegationViolationError,
    DeploymentResultStatus,
    MessageType,
    RepositoryRef,
    ResumeMode,
    TaskRequest,
    WorkflowState,
)
from control_plane.memory.providers.neo4j_graph import Neo4jMemoryProvider
from control_plane.persistence.postgres_state import PostgresStateStore
from control_plane.retrieval.retrieval_api import RetrievalAPI
from control_plane.runtimes.adapters import AntigravityRuntime, CopilotRuntime
from control_plane.runtimes.adk_native import ADKNativeRuntime
from control_plane.runtimes.router import RuntimeRouter
from control_plane.tools.policy import ToolPolicyEngine
from control_plane.tools.providers.deployment_tools import ReleaseDeploymentToolProvider
from control_plane.tools.providers.verification_tools import (
    HttpSmokeToolProvider,
    ObservabilityToolProvider,
    PlaywrightBrowserToolProvider,
)
from control_plane.tools.registry import ToolRegistry
from tests.scenarios.conftest import init_synthetic_repo


def _make_sup(
    pg: PostgresStateStore,
    neo4j_drv,
    minio: MinioArtifactStore,
    *,
    external_runtimes=None,
    extra_tools=None,
) -> Supervisor:
    provider = Neo4jMemoryProvider(neo4j_drv)
    return Supervisor(
        pg_store=pg,
        neo4j_provider=provider,
        retrieval_api=RetrievalAPI(neo4j_drv, provider),
        artifact_store=minio,
        external_runtimes=external_runtimes,
        extra_tool_providers=extra_tools,
    )


async def test_s01_simple_change_reaches_completed(
    clean_postgres: PostgresStateStore,
    clean_neo4j,
    minio_store: MinioArtifactStore,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "s01"
    commit = init_synthetic_repo(repo)
    sup = _make_sup(
        clean_postgres,
        clean_neo4j,
        minio_store,
        extra_tools=[
            ReleaseDeploymentToolProvider(),
            HttpSmokeToolProvider(),
            PlaywrightBrowserToolProvider(),
            ObservabilityToolProvider(),
        ],
    )
    res = await sup.run_full_lifecycle(
        TaskRequest(objective="S1 add sub", repository_ref=RepositoryRef(repo_name="s01", repo_path=str(repo), commit_sha=commit)),
        task_id="scen-s01",
        planned_edits={"src/svc/math_api.py": "def add(a: int, b: int) -> int:\n    return a + b\n\ndef sub(a: int, b: int) -> int:\n    return a - b\n"},
    )
    assert res.execution.current_state == WorkflowState.COMPLETED


async def test_s02_developer_tests_fail_reenter_implementing(
    clean_postgres: PostgresStateStore,
    clean_neo4j,
    minio_store: MinioArtifactStore,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "s02"
    commit = init_synthetic_repo(repo)
    sup = _make_sup(clean_postgres, clean_neo4j, minio_store)
    broken = {
        "src/svc/math_api.py": "def add(a: int, b: int) -> int:\n    return a - b\n",
    }
    fixed = {
        "src/svc/math_api.py": "def add(a: int, b: int) -> int:\n    return a + b\n\ndef ok() -> int:\n    return 1\n",
    }
    res = await sup.run_to_approval(
        TaskRequest(objective="S2 fix failing test", repository_ref=RepositoryRef(repo_name="s02", repo_path=str(repo), commit_sha=commit)),
        task_id="scen-s02",
        iteration_edits=[broken, fixed],
    )
    assert res.execution.current_state == WorkflowState.APPROVED
    assert any(e.event_type == "DEVELOPER_TESTS_FAILED" for e in clean_postgres.get_events("scen-s02"))


async def test_s03_qa_detects_regression_sends_fix_request_and_fixes(
    clean_postgres: PostgresStateStore,
    clean_neo4j,
    minio_store: MinioArtifactStore,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "s03"
    commit = init_synthetic_repo(repo)
    sup = _make_sup(clean_postgres, clean_neo4j, minio_store)
    edit1 = {"src/svc/math_api.py": "def add(a: int, b: int) -> int:\n    return a + b\n\ndef mul(a: int, b: int) -> int:\n    return a * b\n"}
    edit2 = {"src/svc/math_api.py": "def add(a: int, b: int) -> int:\n    return a + b\n\ndef mul(a: int, b: int) -> int:\n    return int(a) * int(b)\n"}
    res = await sup.run_to_approval(
        TaskRequest(objective="S3 QA regression", repository_ref=RepositoryRef(repo_name="s03", repo_path=str(repo), commit_sha=commit)),
        task_id="scen-s03",
        iteration_edits=[edit1, edit2],
        qa_decisions=[
            {"force_verdict": "FAIL", "force_findings": [{"severity": "error", "summary": "QA caught type regression"}]},
            {"force_verdict": "PASS"},
        ],
    )
    assert res.execution.current_state == WorkflowState.APPROVED
    events = [e.event_type for e in clean_postgres.get_events("scen-s03")]
    assert "QA_FAILED" in events
    fix_msgs = [m for m in sup.message_bus.history("scen-s03") if m.message_type == MessageType.FIX_REQUEST]
    assert len(fix_msgs) >= 1
    assert fix_msgs[0].sender_profile == AgentProfileName.QA


async def test_s04_reviewer_requests_changes_twice_and_caps_at_three(
    clean_postgres: PostgresStateStore,
    clean_neo4j,
    minio_store: MinioArtifactStore,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "s04"
    commit = init_synthetic_repo(repo)
    sup = _make_sup(clean_postgres, clean_neo4j, minio_store)
    edit = {"src/svc/math_api.py": "def add(a: int, b: int) -> int:\n    return a + b\n\ndef div2(a: int) -> int:\n    return a // 2\n"}
    res = await sup.run_to_approval(
        TaskRequest(objective="S4 review twice", repository_ref=RepositoryRef(repo_name="s04", repo_path=str(repo), commit_sha=commit)),
        task_id="scen-s04",
        iteration_edits=[edit, edit, edit],
        review_decisions=[
            {"force_verdict": "CHANGES_REQUESTED"},
            {"force_verdict": "CHANGES_REQUESTED"},
            {"force_verdict": "APPROVE"},
        ],
    )
    assert res.execution.current_state == WorkflowState.APPROVED
    assert res.review.iteration == 3


async def test_s05_depth_3_child_spawn_rejected_with_audit(
    clean_postgres: PostgresStateStore,
    clean_neo4j,
    minio_store: MinioArtifactStore,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "s05"
    commit = init_synthetic_repo(repo)
    sup = _make_sup(clean_postgres, clean_neo4j, minio_store)
    await sup.run_to_approval(
        TaskRequest(objective="S5 depth guard", repository_ref=RepositoryRef(repo_name="s05", repo_path=str(repo), commit_sha=commit)),
        task_id="scen-s05",
        planned_edits={"src/svc/math_api.py": "def add(a: int, b: int) -> int:\n    return a + b\n\ndef f5() -> int:\n    return 5\n"},
    )
    with pytest.raises(DelegationViolationError):
        await sup.spawn_specialist(
            "scen-s05",
            parent_invocation_id="inv-child",
            parent_profile=AgentProfileName.DEVELOPER,
            parent_depth=2,
            specialist_profile=AgentProfileName.REPOSITORY_EXPLORER,
            objective="Too deep",
        )
    assert any(e.event_type == "CHILD_SPAWN_REJECTED" for e in clean_postgres.get_events("scen-s05"))


async def test_s06_duplicate_specialist_reuses_result(
    clean_postgres: PostgresStateStore,
    clean_neo4j,
    minio_store: MinioArtifactStore,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "s06"
    commit = init_synthetic_repo(repo)
    sup = _make_sup(clean_postgres, clean_neo4j, minio_store)
    await sup.run_to_approval(
        TaskRequest(objective="S6 dedup", repository_ref=RepositoryRef(repo_name="s06", repo_path=str(repo), commit_sha=commit)),
        task_id="scen-s06",
        planned_edits={"src/svc/math_api.py": "def add(a: int, b: int) -> int:\n    return a + b\n\ndef f6() -> int:\n    return 6\n"},
    )
    r1 = await sup.spawn_specialist(
        "scen-s06",
        parent_invocation_id="inv-dev",
        parent_profile=AgentProfileName.DEVELOPER,
        parent_depth=1,
        specialist_profile=AgentProfileName.TEST_EXPLORER,
        objective="Inspect tests",
    )
    r2 = await sup.spawn_specialist(
        "scen-s06",
        parent_invocation_id="inv-dev",
        parent_profile=AgentProfileName.DEVELOPER,
        parent_depth=1,
        specialist_profile=AgentProfileName.TEST_EXPLORER,
        objective="Inspect tests",
    )
    assert r1.invocation_id == r2.invocation_id
    assert clean_postgres.get_task("scen-s06").budgets.child_count == 1


async def test_s07_80_percent_compaction_blocks_spawns_and_preserves_refs(
    clean_postgres: PostgresStateStore,
    clean_neo4j,
    minio_store: MinioArtifactStore,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "s07"
    commit = init_synthetic_repo(repo)
    sup = _make_sup(clean_postgres, clean_neo4j, minio_store)
    # Trigger >=80% token consumption during run_to_approval
    state = await sup.run_to_approval(
        TaskRequest(objective="S7 compaction", repository_ref=RepositoryRef(repo_name="s07", repo_path=str(repo), commit_sha=commit)),
        task_id="scen-s07",
        planned_edits={"src/svc/math_api.py": "def add(a: int, b: int) -> int:\n    return a + b\n\ndef f7() -> int:\n    return 7\n"},
        max_tokens=2300,
    )
    assert state.budgets.compaction_triggered is True
    assert len(state.artifacts.refs) >= 1
    with pytest.raises(DelegationViolationError):
        await sup.spawn_specialist(
            "scen-s07",
            parent_invocation_id="inv-dev",
            parent_profile=AgentProfileName.DEVELOPER,
            parent_depth=1,
            specialist_profile=AgentProfileName.API_SPECIALIST,
            objective="Blocked after 80% compaction",
        )


async def test_s08_supervisor_crash_after_qa_resumes_at_reviewer(
    clean_postgres: PostgresStateStore,
    clean_neo4j,
    minio_store: MinioArtifactStore,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "s08"
    commit = init_synthetic_repo(repo)
    sup = _make_sup(clean_postgres, clean_neo4j, minio_store)
    from control_plane.tools.workspace import LocalBranchWorkspace

    ws = LocalBranchWorkspace(repo, task_id="scen-s08", base_branch="main")
    ws.write_text("src/svc/math_api.py", "def add(a: int, b: int) -> int:\n    return a + b\n\ndef s8() -> int:\n    return 8\n")
    ws.git_commit("s8 impl")

    from control_plane.domain import TaskIdentity, TaskState
    from control_plane.observability.events import make_event

    st = TaskState(
        identity=TaskIdentity(task_id="scen-s08", correlation_id="c-s08", version=1),
        request=TaskRequest(objective="S8 crash resume", repository_ref=RepositoryRef(repo_name="s08", repo_path=str(repo), commit_sha=commit)),
    )
    e1 = make_event(task_id="scen-s08", correlation_id="c-s08", event_type="TASK_RECEIVED", actor="supervisor", state_version=1)
    st.audit.events.append(e1)
    clean_postgres.create_task(writer_id="supervisor", initial_state=st, events=[e1])
    for wf, et in [
        (WorkflowState.PLANNED, "TASK_PLANNED"),
        (WorkflowState.IMPLEMENTING, "DEVELOPER_DISPATCHED"),
        (WorkflowState.IMPLEMENTED, "TASK_IMPLEMENTED"),
        (WorkflowState.QA_VALIDATING, "QA_DISPATCHED"),
        (WorkflowState.REVIEWING, "QA_PASSED"),
    ]:
        st = sup._transition(
            st,
            target_state=wf,
            event_type=et,
            payload={},
            mutate=lambda s: setattr(s.implementation, "branch_name", "agent/task-scen-s08"),
            checkpoint_next_profile=AgentProfileName.REVIEWER if wf == WorkflowState.REVIEWING else None,
        )
    resumed = await sup.resume_task("scen-s08")
    assert resumed.execution.current_state == WorkflowState.APPROVED
    ev_types = [e.event_type for e in clean_postgres.get_events("scen-s08")]
    assert ev_types.count("TASK_IMPLEMENTED") == 1
    assert ev_types.count("QA_PASSED") == 1


async def test_s09_ambiguous_deploy_verifies_target_before_retry(
    clean_postgres: PostgresStateStore,
    clean_neo4j,
    minio_store: MinioArtifactStore,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "s09"
    commit = init_synthetic_repo(repo)
    deployer = ReleaseDeploymentToolProvider(
        initial_version="0.1.0",
        deploy_outcomes=[DeploymentResultStatus.UNKNOWN],
        version_already_updated_on_unknown=False,
    )
    sup = _make_sup(
        clean_postgres,
        clean_neo4j,
        minio_store,
        extra_tools=[deployer, HttpSmokeToolProvider(), PlaywrightBrowserToolProvider(), ObservabilityToolProvider()],
    )
    # Second deploy succeeds after verify confirms target was still 0.1.0
    deployer._outcomes = [DeploymentResultStatus.UNKNOWN, DeploymentResultStatus.SUCCEEDED]
    res = await sup.run_full_lifecycle(
        TaskRequest(objective="S9 unknown deploy retry", repository_ref=RepositoryRef(repo_name="s09", repo_path=str(repo), commit_sha=commit)),
        task_id="scen-s09",
        planned_edits={"src/svc/math_api.py": "def add(a: int, b: int) -> int:\n    return a + b\n\ndef f9() -> int:\n    return 9\n"},
        artifact_version="0.2.0",
    )
    assert res.execution.current_state == WorkflowState.COMPLETED
    assert len(deployer.verify_calls) == 1
    assert len(deployer.deploy_calls) == 2


async def test_s10_production_smoke_failure_triggers_rollback(
    clean_postgres: PostgresStateStore,
    clean_neo4j,
    minio_store: MinioArtifactStore,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "s10"
    commit = init_synthetic_repo(repo)
    deployer = ReleaseDeploymentToolProvider(initial_version="0.1.0")
    sup = _make_sup(
        clean_postgres,
        clean_neo4j,
        minio_store,
        extra_tools=[deployer, HttpSmokeToolProvider(check_passes=False), PlaywrightBrowserToolProvider(), ObservabilityToolProvider()],
    )
    res = await sup.run_full_lifecycle(
        TaskRequest(objective="S10 smoke fail", repository_ref=RepositoryRef(repo_name="s10", repo_path=str(repo), commit_sha=commit)),
        task_id="scen-s10",
        planned_edits={"src/svc/math_api.py": "def add(a: int, b: int) -> int:\n    return a + b\n\ndef f10() -> int:\n    return 10\n"},
        artifact_version="0.2.0",
    )
    assert res.execution.current_state == WorkflowState.ROLLBACK_REQUIRED
    assert res.deployment.result == DeploymentResultStatus.ROLLED_BACK
    assert deployer.active_version == "0.1.0"


def test_s11_s12_s13_copilot_rejection_playwright_injection_and_provider_denial(tmp_path: Path) -> None:
    from control_plane.tools.providers.filesystem import FilesystemToolProvider
    from control_plane.tools.providers.git_tools import GitToolProvider
    from control_plane.tools.providers.shell_build_test import ShellBuildTestToolProvider
    from control_plane.tools.workspace import LocalBranchWorkspace

    repo = tmp_path / "s11"
    init_synthetic_repo(repo)
    ws = LocalBranchWorkspace(repo, task_id="scen-s11", base_branch="main")

    # S11: VS Code-only Copilot rejected; ADK Native selected
    copilot = CopilotRuntime(sdk_or_cli_available=False, vscode_extension_only=True)
    policy = ToolPolicyEngine()
    dev_reg = ToolRegistry(policy)
    dev_reg.register_provider(FilesystemToolProvider(ws))
    dev_reg.register_provider(GitToolProvider(ws))
    dev_reg.register_provider(ShellBuildTestToolProvider(ws))

    dev_router = RuntimeRouter(
        runtimes={"copilot": copilot, "adk_native": ADKNativeRuntime(dev_reg)},
        tool_registry=dev_reg,
        policy_engine=policy,
    )
    dev_cfg = load_profile_config(AgentProfileName.DEVELOPER)
    dev_decision = dev_router.select_runtime(dev_cfg)
    assert dev_decision.selected_runtime_id == "adk_native"
    assert "non_programmatic_surface" in dev_decision.rejected_candidates["copilot"]

    # S12: Playwright browser capability provenance on PRODUCTION_VERIFIER
    ver_reg = ToolRegistry(policy)
    ver_reg.register_provider(HttpSmokeToolProvider())
    ver_reg.register_provider(PlaywrightBrowserToolProvider(healthy=True))
    ver_reg.register_provider(ObservabilityToolProvider())
    ver_router = RuntimeRouter(
        runtimes={"adk_native": ADKNativeRuntime(ver_reg)},
        tool_registry=ver_reg,
        policy_engine=policy,
    )
    ver_cfg = load_profile_config(AgentProfileName.PRODUCTION_VERIFIER)
    ver_decision = ver_router.select_runtime(ver_cfg)
    assert ver_decision.selected_runtime_id == "adk_native"
    assert (
        "injected_provider:playwright_browser"
        in ver_decision.capability_report.provenance[ver_cfg.required_capabilities[1]]
    )

    # S13: Unhealthy browser provider raises CAPABILITY_UNAVAILABLE
    bad_reg = ToolRegistry(policy)
    bad_reg.register_provider(HttpSmokeToolProvider())
    bad_reg.register_provider(PlaywrightBrowserToolProvider(healthy=False))
    bad_reg.register_provider(ObservabilityToolProvider())
    bad_router = RuntimeRouter(runtimes={"adk_native": ADKNativeRuntime(bad_reg)}, tool_registry=bad_reg, policy_engine=policy)
    with pytest.raises(CapabilityUnavailableError):
        bad_router.select_runtime(ver_cfg)


async def test_s14_s15_ide_close_continuity_and_midtask_runtime_failover(
    clean_postgres: PostgresStateStore,
    clean_neo4j,
    minio_store: MinioArtifactStore,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "s14"
    commit = init_synthetic_repo(repo)
    ag_ide = AntigravityRuntime(sdk_available=True, ide_closed=True)
    sup14 = _make_sup(clean_postgres, clean_neo4j, minio_store, external_runtimes={"antigravity": ag_ide})
    r14 = await sup14.run_to_approval(
        TaskRequest(objective="S14 IDE closed", repository_ref=RepositoryRef(repo_name="s14", repo_path=str(repo), commit_sha=commit)),
        task_id="scen-s14",
        planned_edits={"src/svc/math_api.py": "def add(a: int, b: int) -> int:\n    return a + b\n\ndef f14() -> int:\n    return 14\n"},
    )
    assert r14.execution.current_state == WorkflowState.APPROVED

    repo15 = tmp_path / "s15"
    commit15 = init_synthetic_repo(repo15)
    ag_fail = AntigravityRuntime(sdk_available=True, fail_mid_task=True)
    sup15 = _make_sup(clean_postgres, clean_neo4j, minio_store, external_runtimes={"antigravity": ag_fail})
    r15 = await sup15.run_to_approval(
        TaskRequest(objective="S15 midtask fail", repository_ref=RepositoryRef(repo_name="s15", repo_path=str(repo15), commit_sha=commit15)),
        task_id="scen-s15",
        planned_edits={"src/svc/math_api.py": "def add(a: int, b: int) -> int:\n    return a + b\n\ndef f15() -> int:\n    return 15\n"},
    )
    assert r15.execution.current_state == WorkflowState.APPROVED
    assert r15.runtime_invocation.resume_mode == ResumeMode.CROSS_RUNTIME or any(
        e.event_type == "RUNTIME_INTERRUPTED" for e in clean_postgres.get_events("scen-s15")
    )
