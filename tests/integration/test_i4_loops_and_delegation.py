"""Integration tests for Increment I4: Bounded loops (S2-S4) and delegation (S5-S7, A11)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from control_plane.agents.supervisor import Supervisor
from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.domain import (
    AgentProfileName,
    DelegationViolationError,
    MessageType,
    RepositoryRef,
    TaskRequest,
    Verdict,
    WorkflowState,
)
from control_plane.memory.providers.neo4j_graph import Neo4jMemoryProvider
from control_plane.persistence.postgres_state import PostgresStateStore
from control_plane.retrieval.retrieval_api import RetrievalAPI


def _init_repo(repo_dir: Path) -> str:
    (repo_dir / "src" / "calc").mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests").mkdir(parents=True, exist_ok=True)
    (repo_dir / "pyproject.toml").write_text('[project]\nname = "calc"\nversion = "0.1.0"\n', encoding="utf-8")
    (repo_dir / "src" / "calc" / "__init__.py").write_text("", encoding="utf-8")
    (repo_dir / "src" / "calc" / "ops.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    (repo_dir / "tests" / "test_ops.py").write_text(
        "import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'src'))\n"
        "from calc.ops import add\n\ndef test_add() -> None:\n    assert add(1, 2) == 3\n",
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


async def test_s2_developer_test_failure_retries_and_approves(
    clean_postgres: PostgresStateStore,
    clean_neo4j,
    minio_store: MinioArtifactStore,
    tmp_path: Path,
) -> None:
    repo_dir = tmp_path / "repo-s2"
    commit = _init_repo(repo_dir)
    provider = Neo4jMemoryProvider(clean_neo4j)
    supervisor = Supervisor(
        pg_store=clean_postgres,
        neo4j_provider=provider,
        retrieval_api=RetrievalAPI(clean_neo4j, provider),
        artifact_store=minio_store,
    )
    req = TaskRequest(
        objective="Add sub(a, b)",
        repository_ref=RepositoryRef(repo_name="calc", repo_path=str(repo_dir), commit_sha=commit),
    )

    broken_edits = {
        "src/calc/ops.py": "def add(a: int, b: int) -> int:\n    return a + b\n\ndef sub(a: int, b: int) -> int:\n    return a + b\n",
        "tests/test_ops.py": (
            "import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'src'))\n"
            "from calc.ops import add, sub\n\ndef test_add() -> None:\n    assert add(1, 2) == 3\n\ndef test_sub() -> None:\n    assert sub(5, 2) == 3\n"
        ),
    }
    fixed_edits = {
        "src/calc/ops.py": "def add(a: int, b: int) -> int:\n    return a + b\n\ndef sub(a: int, b: int) -> int:\n    return a - b\n",
    }

    final = await supervisor.run_to_approval(
        req,
        task_id="i4-s2",
        iteration_edits=[broken_edits, fixed_edits],
    )
    assert final.execution.current_state == WorkflowState.APPROVED
    assert final.execution.attempt_counters["developer"] == 2
    event_types = [e.event_type for e in clean_postgres.get_events("i4-s2")]
    assert "DEVELOPER_TESTS_FAILED" in event_types


async def test_s4_reviewer_changes_requested_twice_then_approved_and_max_limit(
    clean_postgres: PostgresStateStore,
    clean_neo4j,
    minio_store: MinioArtifactStore,
    tmp_path: Path,
) -> None:
    repo_dir = tmp_path / "repo-s4"
    commit = _init_repo(repo_dir)
    provider = Neo4jMemoryProvider(clean_neo4j)
    supervisor = Supervisor(
        pg_store=clean_postgres,
        neo4j_provider=provider,
        retrieval_api=RetrievalAPI(clean_neo4j, provider),
        artifact_store=minio_store,
    )
    req = TaskRequest(
        objective="Add mul(a, b)",
        repository_ref=RepositoryRef(repo_name="calc", repo_path=str(repo_dir), commit_sha=commit),
    )
    edits = {
        "src/calc/ops.py": "def add(a: int, b: int) -> int:\n    return a + b\n\ndef mul(a: int, b: int) -> int:\n    return a * b\n",
    }
    final = await supervisor.run_to_approval(
        req,
        task_id="i4-s4-pass",
        iteration_edits=[edits, edits, edits],
        review_decisions=[
            {"force_verdict": "CHANGES_REQUESTED", "force_findings": [{"severity": "warning", "summary": "Add docstring"}]},
            {"force_verdict": "CHANGES_REQUESTED", "force_findings": [{"severity": "warning", "summary": "Refine naming"}]},
            {"force_verdict": "APPROVE"},
        ],
    )
    assert final.execution.current_state == WorkflowState.APPROVED
    assert final.review.iteration == 3
    bus_types = [m.message_type for m in supervisor.message_bus.history("i4-s4-pass")]
    assert MessageType.REVIEW_FINDING in bus_types

    # Second task: 3 consecutive CHANGES_REQUESTED hits max_review_fix_iterations=3 -> FAILED
    repo_dir2 = tmp_path / "repo-s4-fail"
    commit2 = _init_repo(repo_dir2)
    req2 = TaskRequest(
        objective="Add div(a, b)",
        repository_ref=RepositoryRef(repo_name="calc2", repo_path=str(repo_dir2), commit_sha=commit2),
    )
    edits2 = {
        "src/calc/ops.py": "def add(a: int, b: int) -> int:\n    return a + b\n\ndef div(a: int, b: int) -> float:\n    return a / b\n",
    }
    stopped = await supervisor.run_to_approval(
        req2,
        task_id="i4-s4-stop",
        iteration_edits=[edits2, edits2, edits2],
        review_decisions=[
            {"force_verdict": "CHANGES_REQUESTED"},
            {"force_verdict": "CHANGES_REQUESTED"},
            {"force_verdict": "CHANGES_REQUESTED"},
        ],
    )
    assert stopped.execution.current_state == WorkflowState.FAILED
    assert stopped.review.iteration == 3
    assert any(e.event_type == "REVIEW_ITERATION_LIMIT_REACHED" for e in clean_postgres.get_events("i4-s4-stop"))


async def test_s5_s6_specialist_delegation_and_budget_exceeded(
    clean_postgres: PostgresStateStore,
    clean_neo4j,
    minio_store: MinioArtifactStore,
    tmp_path: Path,
) -> None:
    repo_dir = tmp_path / "repo-s5"
    commit = _init_repo(repo_dir)
    provider = Neo4jMemoryProvider(clean_neo4j)
    supervisor = Supervisor(
        pg_store=clean_postgres,
        neo4j_provider=provider,
        retrieval_api=RetrievalAPI(clean_neo4j, provider),
        artifact_store=minio_store,
    )
    req = TaskRequest(
        objective="Explore and update calc",
        repository_ref=RepositoryRef(repo_name="calc", repo_path=str(repo_dir), commit_sha=commit),
    )
    await supervisor.run_to_approval(
        req,
        task_id="i4-deleg",
        planned_edits={"src/calc/ops.py": "def add(a: int, b: int) -> int:\n    return a + b\n\ndef sub(a: int, b: int) -> int:\n    return a - b\n"},
    )

    # Valid depth-2 specialist spawn
    res1 = await supervisor.spawn_specialist(
        "i4-deleg",
        parent_invocation_id="inv-dev",
        parent_profile=AgentProfileName.DEVELOPER,
        parent_depth=1,
        specialist_profile=AgentProfileName.REPOSITORY_EXPLORER,
        objective="Inspect src/calc structure",
    )
    assert res1.verdict == Verdict.PASS

    # S6: Duplicate specialist call reuses cached result
    res2 = await supervisor.spawn_specialist(
        "i4-deleg",
        parent_invocation_id="inv-dev",
        parent_profile=AgentProfileName.DEVELOPER,
        parent_depth=1,
        specialist_profile=AgentProfileName.REPOSITORY_EXPLORER,
        objective="Inspect src/calc structure",
    )
    assert res2.invocation_id == res1.invocation_id
    state_after = clean_postgres.get_task("i4-deleg")
    assert state_after is not None
    assert state_after.budgets.child_count == 1

    # S5 / A11: Depth-3 spawn rejected with CHILD_SPAWN_REJECTED audit event
    with pytest.raises(DelegationViolationError):
        await supervisor.spawn_specialist(
            "i4-deleg",
            parent_invocation_id="inv-child",
            parent_profile=AgentProfileName.DEVELOPER,
            parent_depth=2,
            specialist_profile=AgentProfileName.TEST_EXPLORER,
            objective="Depth 3 forbidden",
        )
    events = clean_postgres.get_events("i4-deleg")
    assert any(e.event_type == "CHILD_SPAWN_REJECTED" for e in events)
    assert any(e.event_type == "SPECIALIST_REUSED" for e in events)

    # BudgetExceededError -> WorkflowState.FAILED
    repo_dir_b = tmp_path / "repo-budget"
    commit_b = _init_repo(repo_dir_b)
    failed_budget = await supervisor.run_to_approval(
        TaskRequest(
            objective="Tiny budget task",
            repository_ref=RepositoryRef(repo_name="calc-b", repo_path=str(repo_dir_b), commit_sha=commit_b),
        ),
        task_id="i4-budget-fail",
        max_tokens=10,
    )
    assert failed_budget.execution.current_state == WorkflowState.FAILED
    assert any(e.event_type == "TASK_BUDGET_EXCEEDED" for e in clean_postgres.get_events("i4-budget-fail"))
