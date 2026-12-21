"""Integration tests for Increment I0 against live PostgreSQL, Neo4j, and MinIO."""

from __future__ import annotations

import pytest
from ulid import ULID

from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.domain import (
    ControlPlaneEvent,
    OptimisticConcurrencyError,
    RepositoryRef,
    SingleWriterViolationError,
    TaskIdentity,
    TaskRequest,
    TaskState,
    WorkflowState,
)
from control_plane.persistence.outbox import build_outbox_record
from control_plane.persistence.postgres_state import PostgresStateStore


def test_postgres_atomic_transition_single_writer_and_outbox(pg_store: PostgresStateStore) -> None:
    task_id = f"t-{ULID()}"
    corr_id = f"c-{ULID()}"
    state = TaskState(
        identity=TaskIdentity(task_id=task_id, correlation_id=corr_id, version=1),
        request=TaskRequest(
            objective="Test PostgreSQL spine",
            acceptance_criteria=["persisted"],
            repository_ref=RepositoryRef(repo_name="synthetic", repo_path="/tmp/synthetic"),
        ),
    )

    with pytest.raises(SingleWriterViolationError):
        pg_store.create_task(writer_id="developer", initial_state=state)

    pg_store.create_task(
        writer_id="supervisor",
        initial_state=state,
        events=[
            ControlPlaneEvent(
                event_id=str(ULID()),
                task_id=task_id,
                correlation_id=corr_id,
                event_type="TASK_RECEIVED",
                actor="supervisor",
                state_version=1,
            )
        ],
    )

    next_state = state.model_copy(deep=True)
    next_state.identity.version = 2
    next_state.execution.current_state = WorkflowState.PLANNED

    outbox_rec = build_outbox_record(
        topic="task.planned",
        aggregate_type="Task",
        aggregate_id=task_id,
        idempotency_key=f"plan:{task_id}:v2",
        payload={"task_id": task_id, "state": "PLANNED"},
    )
    pg_store.commit_state_transition(
        writer_id="supervisor",
        expected_version=1,
        new_state=next_state,
        events=[
            ControlPlaneEvent(
                event_id=str(ULID()),
                task_id=task_id,
                correlation_id=corr_id,
                event_type="TASK_PLANNED",
                actor="supervisor",
                state_version=2,
            )
        ],
        outbox_records=[outbox_rec],
    )

    loaded = pg_store.get_task(task_id)
    assert loaded is not None
    assert loaded.identity.version == 2
    assert loaded.execution.current_state == WorkflowState.PLANNED

    events = pg_store.get_events(task_id)
    assert [e.event_type for e in events] == ["TASK_RECEIVED", "TASK_PLANNED"]

    with pytest.raises(OptimisticConcurrencyError):
        pg_store.commit_state_transition(
            writer_id="supervisor",
            expected_version=1,
            new_state=next_state.model_copy(
                update={"identity": TaskIdentity(task_id=task_id, correlation_id=corr_id, version=2)}
            ),
        )


def test_neo4j_constraints_and_indexes_online(neo4j_driver) -> None:
    with neo4j_driver.session() as session:
        constraints = session.run("SHOW CONSTRAINTS YIELD name RETURN name").data()
        indexes = session.run("SHOW INDEXES YIELD name, state, type RETURN name, state, type").data()

    constraint_names = {row["name"] for row in constraints}
    assert "lesson_id_unique" in constraint_names
    assert "component_id_unique" in constraint_names
    assert "outbox_idempotency_unique" in constraint_names

    idx_by_name = {row["name"]: row for row in indexes}
    assert idx_by_name["knowledge_text"]["state"] == "ONLINE"
    assert idx_by_name["lesson_embedding"]["state"] == "ONLINE"


def test_minio_put_and_sha256_verified_get(minio_store: MinioArtifactStore) -> None:
    task_id = f"t-{ULID()}"
    payload = b"pytest passed: 3 tests in 0.12s\n"
    ref = minio_store.put_artifact(
        task_id=task_id,
        name="pytest.log",
        content=payload,
        summary="Pytest log",
    )
    assert ref.uri.startswith(f"s3://{minio_store.bucket}/tasks/{task_id}/")
    fetched = minio_store.get_artifact_bytes(ref)
    assert fetched == payload
