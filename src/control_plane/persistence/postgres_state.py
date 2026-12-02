"""Authoritative PostgreSQL Control Plane operational store (ADR-002, ADR-011, ADR-014)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from ulid import ULID

from control_plane.domain.errors import (
    OptimisticConcurrencyError,
    SingleWriterViolationError,
)
from control_plane.domain.events import ControlPlaneEvent, OutboxRecord, OutboxStatus
from control_plane.domain.task_state import TaskState
from control_plane.runtimes.contracts import PortableCheckpoint

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


class PostgresStateStore:
    """Single-writer transactional operational store for TaskState, EventLog, Checkpoints, and Outbox."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    def connect(self) -> psycopg.Connection[Any]:
        return psycopg.connect(self._dsn, row_factory=dict_row)

    def apply_migrations(self) -> None:
        sql_files = sorted(MIGRATIONS_DIR.glob("*.sql"))
        with self.connect() as conn:
            with conn.cursor() as cur:
                for sql_file in sql_files:
                    cur.execute(sql_file.read_text(encoding="utf-8"))
            conn.commit()

    def create_task(
        self,
        *,
        writer_id: str,
        initial_state: TaskState,
        events: list[ControlPlaneEvent] | None = None,
        outbox_records: list[OutboxRecord] | None = None,
    ) -> TaskState:
        self._assert_supervisor_writer(writer_id)
        events = events or []
        outbox_records = outbox_records or []
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO tasks (task_id, correlation_id, version, current_state, state_json, created_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        initial_state.identity.task_id,
                        initial_state.identity.correlation_id,
                        initial_state.identity.version,
                        initial_state.execution.current_state.value,
                        Jsonb(initial_state.model_dump(mode="json")),
                        initial_state.audit.created_at,
                        initial_state.audit.updated_at,
                    ),
                )
                self._insert_events(cur, events)
                self._insert_outbox(cur, outbox_records)
            conn.commit()
        return initial_state

    def commit_state_transition(
        self,
        *,
        writer_id: str,
        expected_version: int,
        new_state: TaskState,
        events: list[ControlPlaneEvent] | None = None,
        outbox_records: list[OutboxRecord] | None = None,
        checkpoint: PortableCheckpoint | None = None,
    ) -> TaskState:
        """Atomically persist TaskState, events, optional PortableCheckpoint, and outbox rows in PostgreSQL."""
        self._assert_supervisor_writer(writer_id)
        if new_state.identity.version != expected_version + 1:
            raise OptimisticConcurrencyError(
                f"Expected new_state.identity.version == {expected_version + 1}, got {new_state.identity.version}"
            )
        events = events or []
        outbox_records = outbox_records or []

        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE tasks
                    SET version = %s,
                        current_state = %s,
                        state_json = %s,
                        updated_at = %s
                    WHERE task_id = %s AND version = %s
                    """,
                    (
                        new_state.identity.version,
                        new_state.execution.current_state.value,
                        Jsonb(new_state.model_dump(mode="json")),
                        datetime.now(UTC),
                        new_state.identity.task_id,
                        expected_version,
                    ),
                )
                if cur.rowcount != 1:
                    raise OptimisticConcurrencyError(
                        f"Optimistic lock failed for task {new_state.identity.task_id} at expected_version={expected_version}"
                    )
                self._insert_events(cur, events)
                self._insert_outbox(cur, outbox_records)
                if checkpoint is not None:
                    cur.execute(
                        """
                        INSERT INTO portable_checkpoints (
                            checkpoint_id, task_id, state_version, workflow_state, checkpoint_json, created_at
                        ) VALUES (%s, %s, %s, %s, %s, %s)
                        """,
                        (
                            checkpoint.checkpoint_id,
                            checkpoint.task_id,
                            checkpoint.state_version,
                            checkpoint.workflow_state.value,
                            Jsonb(checkpoint.model_dump(mode="json")),
                            checkpoint.created_at,
                        ),
                    )
            conn.commit()
        return new_state

    def get_task(self, task_id: str) -> TaskState | None:
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT state_json FROM tasks WHERE task_id = %s", (task_id,))
            row = cur.fetchone()
            if row is None:
                return None
            return TaskState.model_validate(row["state_json"])

    def get_events(self, task_id: str) -> list[ControlPlaneEvent]:
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute(
                """
                    SELECT event_id, task_id, correlation_id, causation_id, event_type,
                           actor, state_version, payload, target_entity_ids, occurred_at
                    FROM task_events
                    WHERE task_id = %s
                    ORDER BY state_version ASC, occurred_at ASC
                    """,
                (task_id,),
            )
            rows = cur.fetchall()
        return [ControlPlaneEvent.model_validate(row) for row in rows]

    def get_latest_checkpoint(self, task_id: str) -> PortableCheckpoint | None:
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute(
                """
                    SELECT checkpoint_json
                    FROM portable_checkpoints
                    WHERE task_id = %s
                    ORDER BY state_version DESC, created_at DESC
                    LIMIT 1
                    """,
                (task_id,),
            )
            row = cur.fetchone()
        if row is None:
            return None
        return PortableCheckpoint.model_validate(row["checkpoint_json"])

    def enqueue_outbox(self, records: list[OutboxRecord]) -> None:
        if not records:
            return
        with self.connect() as conn:
            with conn.cursor() as cur:
                self._insert_outbox(cur, records)
            conn.commit()

    def fetch_pending_outbox(self, *, limit: int = 50) -> list[OutboxRecord]:
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute(
                """
                    SELECT outbox_id, idempotency_key, topic, aggregate_type, aggregate_id,
                           ontology_version, payload, status, attempts, created_at, processed_at
                    FROM transactional_outbox
                    WHERE status = 'PENDING'
                    ORDER BY created_at ASC
                    LIMIT %s
                    """,
                (limit,),
            )
            rows = cur.fetchall()
        return [OutboxRecord.model_validate(row) for row in rows]

    def mark_outbox_processed(self, outbox_id: str) -> None:
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE transactional_outbox
                    SET status = %s,
                        attempts = attempts + 1,
                        processed_at = %s
                    WHERE outbox_id = %s
                    """,
                    (OutboxStatus.PROCESSED.value, datetime.now(UTC), outbox_id),
                )
            conn.commit()

    def mark_outbox_failed(
        self,
        outbox_id: str,
        error_message: str,
        *,
        max_attempts: int = 3,
    ) -> OutboxStatus:
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE transactional_outbox
                    SET attempts = attempts + 1,
                        status = CASE WHEN attempts + 1 >= %s THEN %s ELSE %s END,
                        last_error = %s
                    WHERE outbox_id = %s
                    RETURNING status
                    """,
                    (
                        max_attempts,
                        OutboxStatus.FAILED.value,
                        OutboxStatus.PENDING.value,
                        error_message[:1024],
                        outbox_id,
                    ),
                )
                row = cur.fetchone()
            conn.commit()
        return OutboxStatus(row["status"]) if row else OutboxStatus.FAILED

    def acquire_lease(self, task_id: str, holder_id: str, *, ttl_seconds: int = 60) -> bool:
        now = datetime.now(UTC)
        expires = now + timedelta(seconds=ttl_seconds)
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO task_leases (task_id, holder_id, acquired_at, expires_at)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (task_id) DO UPDATE
                    SET holder_id = EXCLUDED.holder_id,
                        acquired_at = EXCLUDED.acquired_at,
                        expires_at = EXCLUDED.expires_at
                    WHERE task_leases.expires_at < %s OR task_leases.holder_id = EXCLUDED.holder_id
                    """,
                    (task_id, holder_id, now, expires, now),
                )
                acquired = cur.rowcount == 1
            conn.commit()
        return acquired

    def record_usage_telemetry(
        self,
        *,
        task_id: str,
        profile: str,
        runtime_id: str,
        tokens_used: int,
        tool_calls: int,
        duration_ms: int,
        cost_usd: float | None = None,
    ) -> None:
        """Persist passive ADR-008 telemetry fields (zero runtime scoring in V1)."""
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO usage_telemetry (
                        telemetry_id, task_id, profile, runtime_id, tokens_used, tool_calls, duration_ms, cost_usd
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        str(ULID()),
                        task_id,
                        profile,
                        runtime_id,
                        tokens_used,
                        tool_calls,
                        duration_ms,
                        cost_usd,
                    ),
                )
            conn.commit()

    def export_task_snapshot(self, task_id: str) -> dict[str, Any]:
        state = self.get_task(task_id)
        if state is None:
            raise ValueError(f"Task {task_id!r} not found")
        events = self.get_events(task_id)
        checkpoint = self.get_latest_checkpoint(task_id)
        return {
            "task": state.model_dump(mode="json"),
            "events": [e.model_dump(mode="json") for e in events],
            "checkpoint": checkpoint.model_dump(mode="json") if checkpoint else None,
        }

    def restore_task_snapshot(self, snapshot: dict[str, Any]) -> TaskState:
        state = TaskState.model_validate(snapshot["task"])
        events = [ControlPlaneEvent.model_validate(e) for e in snapshot.get("events", [])]
        ckpt = (
            PortableCheckpoint.model_validate(snapshot["checkpoint"])
            if snapshot.get("checkpoint")
            else None
        )
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM tasks WHERE task_id = %s", (state.identity.task_id,))
                cur.execute(
                    """
                    INSERT INTO tasks (task_id, correlation_id, version, current_state, state_json, created_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        state.identity.task_id,
                        state.identity.correlation_id,
                        state.identity.version,
                        state.execution.current_state.value,
                        Jsonb(state.model_dump(mode="json")),
                        state.audit.created_at,
                        state.audit.updated_at,
                    ),
                )
                self._insert_events(cur, events)
                if ckpt is not None:
                    cur.execute(
                        """
                        INSERT INTO portable_checkpoints (
                            checkpoint_id, task_id, state_version, workflow_state, checkpoint_json, created_at
                        ) VALUES (%s, %s, %s, %s, %s, %s)
                        """,
                        (
                            ckpt.checkpoint_id,
                            ckpt.task_id,
                            ckpt.state_version,
                            ckpt.workflow_state.value,
                            Jsonb(ckpt.model_dump(mode="json")),
                            ckpt.created_at,
                        ),
                    )
            conn.commit()
        return state

    @staticmethod
    def _assert_supervisor_writer(writer_id: str) -> None:
        if writer_id != "supervisor":
            raise SingleWriterViolationError(
                f"ADR-002 Single-Writer Violation: writer_id={writer_id!r} cannot mutate TaskState"
            )

    @staticmethod
    def _insert_events(cur: psycopg.Cursor[Any], events: list[ControlPlaneEvent]) -> None:
        for evt in events:
            cur.execute(
                """
                INSERT INTO task_events (
                    event_id, task_id, correlation_id, causation_id, event_type,
                    actor, state_version, payload, target_entity_ids, occurred_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    evt.event_id,
                    evt.task_id,
                    evt.correlation_id,
                    evt.causation_id,
                    evt.event_type,
                    evt.actor,
                    evt.state_version,
                    Jsonb(evt.payload),
                    Jsonb(evt.target_entity_ids),
                    evt.occurred_at,
                ),
            )

    @staticmethod
    def _insert_outbox(cur: psycopg.Cursor[Any], records: list[OutboxRecord]) -> None:
        for rec in records:
            cur.execute(
                """
                INSERT INTO transactional_outbox (
                    outbox_id, idempotency_key, topic, aggregate_type, aggregate_id,
                    ontology_version, payload, status, attempts, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (idempotency_key) DO NOTHING
                """,
                (
                    rec.outbox_id,
                    rec.idempotency_key,
                    rec.topic,
                    rec.aggregate_type,
                    rec.aggregate_id,
                    rec.ontology_version,
                    Jsonb(rec.payload),
                    rec.status.value,
                    rec.attempts,
                    rec.created_at,
                ),
            )
