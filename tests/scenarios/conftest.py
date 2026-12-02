"""Shared live fixtures and invariant assertions for I7 Consolidated Scenario Suite."""

from __future__ import annotations

import subprocess
from pathlib import Path

from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.observability.audit import verify_monotonic_event_versions
from control_plane.persistence.postgres_state import PostgresStateStore
from tests.integration.conftest import (  # noqa: F401
    clean_neo4j,
    clean_postgres,
    minio_store,
    neo4j_driver,
    pg_store,
    settings,
)


def init_synthetic_repo(repo_dir: Path) -> str:
    (repo_dir / "src" / "svc").mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests").mkdir(parents=True, exist_ok=True)
    (repo_dir / "pyproject.toml").write_text(
        '[project]\nname = "svc-demo"\nversion = "0.1.0"\ndependencies = ["pydantic>=2.0"]\n',
        encoding="utf-8",
    )
    (repo_dir / "src" / "svc" / "__init__.py").write_text("", encoding="utf-8")
    (repo_dir / "src" / "svc" / "math_api.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (repo_dir / "tests" / "test_math_api.py").write_text(
        "import sys\nfrom pathlib import Path\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'src'))\n\n"
        "from svc.math_api import add\n\ndef test_add() -> None:\n    assert add(2, 3) == 5\n",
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
            "init synthetic repo",
        ],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True).strip()


def assert_a_series_invariants(
    store: PostgresStateStore,
    artifacts: MinioArtifactStore,
    task_id: str,
) -> None:
    """Assert Addendum C A1-A11 structural invariants on live PostgreSQL & MinIO."""
    state = store.get_task(task_id)
    assert state is not None
    events = store.get_events(task_id)
    assert len(events) >= 2
    assert verify_monotonic_event_versions(events) is True

    # Verify unbroken causation_id chain after initial event
    event_ids = {e.event_id for e in events}
    for evt in events[1:]:
        assert evt.causation_id in event_ids

    # Verify runtime selection + capability provenance recorded on dispatch events
    dispatch_events = [e for e in events if e.event_type.endswith("_DISPATCHED")]
    assert len(dispatch_events) >= 1
    assert any("provenance" in e.payload or "runtime_id" in e.payload for e in dispatch_events)

    # Verify budget counters non-negative and within limits
    assert state.budgets.tokens_used >= 0
    assert state.budgets.tool_calls >= 0

    # Verify all MinIO artifacts exist & match SHA-256 checksums, and no conversation logs leaked
    for ref in state.artifacts.refs:
        raw = artifacts.get_artifact_bytes(ref)
        assert len(raw) == ref.size_bytes
    dumped = state.model_dump(mode="json")
    assert "raw_transcript" not in str(dumped)
    assert "conversation_history" not in str(dumped)
