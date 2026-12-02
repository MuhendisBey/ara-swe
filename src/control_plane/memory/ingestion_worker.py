"""Idempotent Knowledge Ingestion Worker (PostgreSQL transactional_outbox -> Neo4j, ADR-011)."""

from __future__ import annotations

from control_plane.domain.events import OutboxStatus
from control_plane.memory.providers.neo4j_graph import Neo4jMemoryProvider
from control_plane.persistence.postgres_state import PostgresStateStore


class KnowledgeIngestionWorker:
    """Consumes PostgreSQL transactional_outbox and writes idempotently to Neo4j."""

    def __init__(
        self,
        pg_store: PostgresStateStore,
        neo4j_provider: Neo4jMemoryProvider,
        *,
        max_attempts: int = 3,
    ) -> None:
        self._pg = pg_store
        self._neo4j = neo4j_provider
        self._max_attempts = max_attempts

    def process_pending_batch(self, *, batch_size: int = 50) -> dict[str, int]:
        pending = self._pg.fetch_pending_outbox(limit=batch_size)
        applied = 0
        deduped = 0
        retryable_errors = 0
        dead_lettered = 0

        for record in pending:
            try:
                was_applied = self._neo4j.apply_outbox_event_idempotent(
                    idempotency_key=record.idempotency_key,
                    topic=record.topic,
                    payload=record.payload,
                )
                self._pg.mark_outbox_processed(record.outbox_id)
                if was_applied:
                    applied += 1
                else:
                    deduped += 1
            except Exception as exc:
                new_status = self._pg.mark_outbox_failed(
                    record.outbox_id,
                    str(exc),
                    max_attempts=self._max_attempts,
                )
                if new_status == OutboxStatus.FAILED:
                    dead_lettered += 1
                else:
                    retryable_errors += 1

        return {
            "fetched": len(pending),
            "applied": applied,
            "deduped": deduped,
            "failed": retryable_errors + dead_lettered,
            "retryable": retryable_errors,
            "dead_lettered": dead_lettered,
        }
