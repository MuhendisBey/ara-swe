"""Transactional Outbox helpers for PostgreSQL -> Neo4j async ingestion (ADR-011)."""

from __future__ import annotations

from typing import Any

from ulid import ULID

from control_plane.domain.events import OutboxRecord, OutboxStatus
from control_plane.domain.ontology import ONTOLOGY_VERSION_V1


def build_outbox_record(
    *,
    topic: str,
    aggregate_type: str,
    aggregate_id: str,
    idempotency_key: str,
    payload: dict[str, Any],
    ontology_version: str = ONTOLOGY_VERSION_V1,
) -> OutboxRecord:
    return OutboxRecord(
        outbox_id=str(ULID()),
        idempotency_key=idempotency_key,
        topic=topic,
        aggregate_type=aggregate_type,
        aggregate_id=aggregate_id,
        ontology_version=ontology_version,
        payload=payload,
        status=OutboxStatus.PENDING,
    )
