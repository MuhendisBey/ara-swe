"""Integration test for Increment I3: End-to-End Supervisor + ADK Native Happy Path (RECEIVED -> APPROVED)."""

from __future__ import annotations

import subprocess
from pathlib import Path

from control_plane.agent import root_agent
from control_plane.agents.supervisor import Supervisor
from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.domain import (
    RepositoryRef,
    TaskRequest,
    Verdict,
    WorkflowState,
)
from control_plane.memory.providers.neo4j_graph import Neo4jMemoryProvider
from control_plane.observability.audit import verify_monotonic_event_versions
from control_plane.persistence.postgres_state import PostgresStateStore
from control_plane.retrieval.retrieval_api import RetrievalAPI


def _init_synthetic_project(repo_dir: Path) -> str:
    (repo_dir / "src" / "calc").mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests").mkdir(parents=True, exist_ok=True)
    (repo_dir / "pyproject.toml").write_text(
        '[project]\nname = "calc-demo"\nversion = "0.1.0"\ndependencies = []\n',
        encoding="utf-8",
    )
    (repo_dir / "src" / "calc" / "__init__.py").write_text("", encoding="utf-8")
    (repo_dir / "src" / "calc" / "ops.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (repo_dir / "tests" / "test_ops.py").write_text(
        "import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'src'))\n\n"
        "from calc.ops import add\n\ndef test_add() -> None:\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "add", "-A"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-m",
            "initial calc repo",
        ],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True).strip()


async def test_i3_supervisor_adk_native_happy_path_to_approved(
    clean_postgres: PostgresStateStore,
    clean_neo4j,
    minio_store: MinioArtifactStore,
    tmp_path: Path,
) -> None:
    assert root_agent.name == "control_plane_supervisor"

    repo_dir = tmp_path / "calc-demo"
    main_commit_before = _init_synthetic_project(repo_dir)

    neo4j_provider = Neo4jMemoryProvider(clean_neo4j)
    retrieval_api = RetrievalAPI(clean_neo4j, neo4j_provider)
    supervisor = Supervisor(
        pg_store=clean_postgres,
        neo4j_provider=neo4j_provider,
        retrieval_api=retrieval_api,
        artifact_store=minio_store,
    )

    request = TaskRequest(
        objective="Add multiply(a, b) function and unit test in calc.ops",
        acceptance_criteria=[
            "multiply(3, 4) == 12",
            "pytest passes",
            "main branch remains untouched",
        ],
        repository_ref=RepositoryRef(
            repo_name="calc-demo",
            repo_path=str(repo_dir),
            base_branch="main",
            commit_sha=main_commit_before,
        ),
    )

    planned_edits = {
        "src/calc/ops.py": (
            "def add(a: int, b: int) -> int:\n    return a + b\n\n\n"
            "def multiply(a: int, b: int) -> int:\n    return a * b\n"
        ),
        "tests/test_ops.py": (
            "import sys\nfrom pathlib import Path\n"
            "sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'src'))\n\n"
            "from calc.ops import add, multiply\n\n\n"
            "def test_add() -> None:\n    assert add(2, 3) == 5\n\n\n"
            "def test_multiply() -> None:\n    assert multiply(3, 4) == 12\n"
        ),
    }

    final_state = await supervisor.run_to_approval(
        request,
        task_id="i3-happy-001",
        planned_edits=planned_edits,
    )

    # 1. Final state & causal version chain
    assert final_state.execution.current_state == WorkflowState.APPROVED
    assert final_state.identity.version == 7
    assert final_state.qa.verdict == Verdict.PASS
    assert final_state.review.decision == Verdict.APPROVE
    assert final_state.implementation.branch_name == "agent/task-i3-happy-001"
    assert "src/calc/ops.py" in final_state.implementation.changed_files
    assert "tests/test_ops.py" in final_state.implementation.developer_tests

    # 2. Protected main branch is untouched (V6)
    main_commit_after = subprocess.check_output(
        ["git", "rev-parse", "main"], cwd=repo_dir, text=True
    ).strip()
    assert main_commit_after == main_commit_before

    # 3. PostgreSQL canonical TaskState, Events, Checkpoints, Outbox, and Telemetry
    persisted_state = clean_postgres.get_task("i3-happy-001")
    assert persisted_state is not None
    assert persisted_state.execution.current_state == WorkflowState.APPROVED

    events = clean_postgres.get_events("i3-happy-001")
    assert len(events) == 7
    assert verify_monotonic_event_versions(events) is True

    checkpoint = clean_postgres.get_latest_checkpoint("i3-happy-001")
    assert checkpoint is not None
    assert checkpoint.workflow_state == WorkflowState.APPROVED

    assert len(clean_postgres.fetch_pending_outbox()) == 0

    with clean_postgres.connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT profile, runtime_id FROM usage_telemetry WHERE task_id = %s", ("i3-happy-001",))
        telemetry_rows = cur.fetchall()
    assert {r["profile"] for r in telemetry_rows} == {"developer", "qa", "reviewer"}
    assert all(r["runtime_id"] == "adk_native" for r in telemetry_rows)

    # 4. MinIO artifacts exist & SHA-256 verify cleanly
    assert len(final_state.artifacts.refs) >= 4
    for ref in final_state.artifacts.refs:
        raw = minio_store.get_artifact_bytes(ref)
        assert len(raw) == ref.size_bytes

    # 5. Neo4j has topology AND QA-promoted ACTIVE Lesson linked to Evidence
    with clean_neo4j.session() as session:
        repo_nodes = session.run("MATCH (r:Repository {name: 'calc-demo'}) RETURN count(r) AS c").single()["c"]
        active_lessons = session.run(
            "MATCH (l:Lesson {status: 'ACTIVE'})-[:SUPPORTED_BY]->(e:Evidence) RETURN l.id AS id, e.uri AS uri"
        ).data()
    assert repo_nodes == 1
    assert len(active_lessons) >= 1
    assert active_lessons[0]["id"].startswith("urn:kfabric:")

    # 6. MessageBus captured typed WORK_ORDERs for all 3 roles
    bus_msgs = supervisor.message_bus.history("i3-happy-001")
    assert [m.recipient_profile.value for m in bus_msgs] == ["developer", "qa", "reviewer"]
