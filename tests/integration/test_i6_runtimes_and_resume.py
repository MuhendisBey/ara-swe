"""Integration tests for Increment I6: External runtime adapters, fallback, and Warm/Cold/Cross-Runtime resume."""

from __future__ import annotations

import subprocess
from pathlib import Path

from control_plane.agents.supervisor import Supervisor
from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.domain import (
    AgentProfileName,
    RepositoryRef,
    ResumeMode,
    TaskIdentity,
    TaskRequest,
    TaskState,
    WorkflowState,
)
from control_plane.memory.providers.neo4j_graph import Neo4jMemoryProvider
from control_plane.observability.events import make_event
from control_plane.persistence.postgres_state import PostgresStateStore
from control_plane.retrieval.retrieval_api import RetrievalAPI
from control_plane.runtimes.adapters import (
    AntigravityRuntime,
    ClaudeCodeRuntime,
    CodexRuntime,
    CopilotRuntime,
)


def _init_repo(repo_dir: Path) -> str:
    (repo_dir / "src" / "pkg").mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests").mkdir(parents=True, exist_ok=True)
    (repo_dir / "pyproject.toml").write_text('[project]\nname = "pkg"\nversion = "0.1.0"\n', encoding="utf-8")
    (repo_dir / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo_dir / "src" / "pkg" / "core.py").write_text("def greet() -> str:\n    return 'hi'\n", encoding="utf-8")
    (repo_dir / "tests" / "test_core.py").write_text(
        "import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'src'))\n"
        "from pkg.core import greet\n\ndef test_greet() -> None:\n    assert greet() == 'hi'\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "add", "-A"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "init"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True).strip()


async def test_s11_s14_s15_external_runtimes_and_midtask_failover(
    clean_postgres: PostgresStateStore,
    clean_neo4j,
    minio_store: MinioArtifactStore,
    tmp_path: Path,
) -> None:
    repo_dir = tmp_path / "repo-i6"
    commit = _init_repo(repo_dir)
    provider = Neo4jMemoryProvider(clean_neo4j)

    # S11 / A3: Copilot VS Code-only is NOT programmatic; Antigravity fails mid-task -> Cross-Runtime failover to ADK Native (S15)
    copilot = CopilotRuntime(sdk_or_cli_available=False, vscode_extension_only=True)
    assert copilot.health().is_programmatic is False
    assert copilot.health().healthy is False

    failing_ag = AntigravityRuntime(sdk_available=True, fail_mid_task=True)
    claude = ClaudeCodeRuntime(cli_available=False)
    codex = CodexRuntime(cli_available=False)

    supervisor = Supervisor(
        pg_store=clean_postgres,
        neo4j_provider=provider,
        retrieval_api=RetrievalAPI(clean_neo4j, provider),
        artifact_store=minio_store,
        external_runtimes={
            "antigravity": failing_ag,
            "copilot": copilot,
            "claude_code": claude,
            "codex": codex,
        },
    )

    edits = {
        "src/pkg/core.py": "def greet() -> str:\n    return 'hi'\n\ndef bye() -> str:\n    return 'bye'\n",
        "tests/test_core.py": (
            "import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'src'))\n"
            "from pkg.core import greet, bye\n\ndef test_greet() -> None:\n    assert greet() == 'hi'\n\ndef test_bye() -> None:\n    assert bye() == 'bye'\n"
        ),
    }

    final = await supervisor.run_to_approval(
        TaskRequest(
            objective="Add bye() helper",
            repository_ref=RepositoryRef(repo_name="pkg", repo_path=str(repo_dir), commit_sha=commit),
        ),
        task_id="i6-failover",
        planned_edits=edits,
    )
    assert final.execution.current_state == WorkflowState.APPROVED
    events = [e.event_type for e in clean_postgres.get_events("i6-failover")]
    assert "RUNTIME_INTERRUPTED" in events

    # S14 / A9: Graphical IDE closes mid-task -> healthy programmatic Antigravity continues unaffected
    repo_dir_ide = tmp_path / "repo-ide"
    commit_ide = _init_repo(repo_dir_ide)
    ag_ide = AntigravityRuntime(sdk_available=True, ide_closed=True)
    sup_ide = Supervisor(
        pg_store=clean_postgres,
        neo4j_provider=provider,
        retrieval_api=RetrievalAPI(clean_neo4j, provider),
        artifact_store=minio_store,
        external_runtimes={"antigravity": ag_ide},
    )
    res_ide = await sup_ide.run_to_approval(
        TaskRequest(
            objective="Continue despite IDE closed",
            repository_ref=RepositoryRef(repo_name="pkg-ide", repo_path=str(repo_dir_ide), commit_sha=commit_ide),
        ),
        task_id="i6-ide-closed",
        planned_edits={"src/pkg/core.py": "def greet() -> str:\n    return 'hi'\n\ndef ping() -> int:\n    return 1\n"},
    )
    assert res_ide.execution.current_state == WorkflowState.APPROVED
    assert len(ag_ide.invocation_history) >= 1


async def test_m1_m2_m11_s8_warm_cold_cross_runtime_and_crash_resume(
    clean_postgres: PostgresStateStore,
    clean_neo4j,
    minio_store: MinioArtifactStore,
    tmp_path: Path,
) -> None:
    repo_dir = tmp_path / "repo-resume"
    commit = _init_repo(repo_dir)
    provider = Neo4jMemoryProvider(clean_neo4j)
    ag = AntigravityRuntime(sdk_available=True)
    supervisor = Supervisor(
        pg_store=clean_postgres,
        neo4j_provider=provider,
        retrieval_api=RetrievalAPI(clean_neo4j, provider),
        artifact_store=minio_store,
        external_runtimes={"antigravity": ag},
    )

    # Seed a task at PLANNED on antigravity, pause it, and test M1 Warm Resume
    tid = "i6-warm-cold"
    req = TaskRequest(
        objective="Add helper and resume",
        repository_ref=RepositoryRef(repo_name="pkg-res", repo_path=str(repo_dir), commit_sha=commit),
    )
    t_state = TaskState(
        identity=TaskIdentity(task_id=tid, correlation_id="corr-res", version=1),
        request=req,
    )
    e1 = make_event(task_id=tid, correlation_id="corr-res", event_type="TASK_RECEIVED", actor="supervisor", state_version=1)
    t_state.audit.events.append(e1)
    clean_postgres.create_task(writer_id="supervisor", initial_state=t_state, events=[e1])
    supervisor._topology_sync.sync_repository(repo_dir, repo_name="pkg-res")

    from control_plane.runtimes.session_metadata import SessionRecord

    t_state = supervisor._transition(
        t_state,
        target_state=WorkflowState.PLANNED,
        event_type="TASK_PLANNED",
        payload={},
        mutate=lambda s: supervisor._set_plan(s, f"agent/task-{tid}"),
        checkpoint_next_profile=AgentProfileName.DEVELOPER,
    )
    supervisor.session_registry.register(
        SessionRecord(runtime_id="antigravity", session_id="ag-warm-001", task_id=tid, profile="developer")
    )
    t_state = supervisor._transition(
        t_state,
        target_state=WorkflowState.IMPLEMENTING,
        event_type="DEVELOPER_DISPATCHED",
        payload={},
        mutate=lambda s: (
            setattr(s.runtime_invocation, "runtime_id", "antigravity"),
            setattr(s.runtime_invocation, "runtime_session_id", "ag-warm-001"),
        ),
    )
    supervisor.pause_task(tid, next_profile=AgentProfileName.DEVELOPER)

    edits = {"src/pkg/core.py": "def greet() -> str:\n    return 'hi'\n\ndef extra() -> int:\n    return 2\n"}
    resumed_warm = await supervisor.resume_task(tid, planned_edits=edits, prefer_warm=True)
    assert resumed_warm.execution.current_state == WorkflowState.APPROVED
    assert any(h["resume_mode"] == "warm" and h["replayed_full_context"] is False for h in ag.invocation_history)

    # M11 Anti-Lock-In + S8 Supervisor crash after QA -> delete ALL vendor sessions and disable vendor runtime -> Cold/Cross-Runtime resume from REVIEWING
    supervisor.session_registry.delete_all_vendor_sessions()
    sup_no_vendor = Supervisor(
        pg_store=clean_postgres,
        neo4j_provider=provider,
        retrieval_api=RetrievalAPI(clean_neo4j, provider),
        artifact_store=minio_store,
        external_runtimes={},  # No external vendor runtimes available!
    )
    # Create crashed task stopped right at REVIEWING (after QA passed)
    repo_dir_s8 = tmp_path / "repo-s8"
    commit_s8 = _init_repo(repo_dir_s8)
    s8_id = "i6-s8-crash"
    # Run happy path first to create real commit on branch, or manually advance to REVIEWING
    from control_plane.tools.workspace import LocalBranchWorkspace

    ws = LocalBranchWorkspace(repo_dir_s8, task_id=s8_id, base_branch="main")
    ws.write_text("src/pkg/core.py", "def greet() -> str:\n    return 'hi'\n\ndef s8() -> int:\n    return 8\n")
    ws.git_commit("s8 change")

    s8_state = TaskState(
        identity=TaskIdentity(task_id=s8_id, correlation_id="corr-s8", version=1),
        request=TaskRequest(
            objective="Resume from REVIEWING after QA crash",
            repository_ref=RepositoryRef(repo_name="pkg-s8", repo_path=str(repo_dir_s8), commit_sha=commit_s8),
        ),
    )
    ev1 = make_event(task_id=s8_id, correlation_id="corr-s8", event_type="TASK_RECEIVED", actor="supervisor", state_version=1)
    s8_state.audit.events.append(ev1)
    clean_postgres.create_task(writer_id="supervisor", initial_state=s8_state, events=[ev1])
    for st, et in [
        (WorkflowState.PLANNED, "TASK_PLANNED"),
        (WorkflowState.IMPLEMENTING, "DEVELOPER_DISPATCHED"),
        (WorkflowState.IMPLEMENTED, "TASK_IMPLEMENTED"),
        (WorkflowState.QA_VALIDATING, "QA_DISPATCHED"),
        (WorkflowState.REVIEWING, "QA_PASSED"),
    ]:
        s8_state = sup_no_vendor._transition(
            s8_state,
            target_state=st,
            event_type=et,
            payload={},
            mutate=lambda s: (
                setattr(s.implementation, "branch_name", f"agent/task-{s8_id}"),
                setattr(s.runtime_invocation, "runtime_id", "antigravity"),
                setattr(s.runtime_invocation, "runtime_session_id", "deleted-vendor-sess"),
            ),
            checkpoint_next_profile=AgentProfileName.REVIEWER if st == WorkflowState.REVIEWING else None,
        )

    resumed_s8 = await sup_no_vendor.resume_task(s8_id)
    assert resumed_s8.execution.current_state == WorkflowState.APPROVED
    assert resumed_s8.runtime_invocation.resume_mode == ResumeMode.CROSS_RUNTIME
    # S8 invariant: Developer and QA were NOT re-run after QA_PASSED!
    s8_events = [e.event_type for e in clean_postgres.get_events(s8_id)]
    assert s8_events.count("TASK_IMPLEMENTED") == 1
    assert s8_events.count("QA_PASSED") == 1
    assert s8_events[-1] == "REVIEW_APPROVED"
