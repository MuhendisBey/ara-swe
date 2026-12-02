"""Control Plane audit event and transactional outbox contracts (ADR-011, Section 5)."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from control_plane.domain.ontology import ONTOLOGY_VERSION_V1


class OutboxStatus(StrEnum):
    PENDING = "PENDING"
    PROCESSED = "PROCESSED"
    FAILED = "FAILED"


class ControlPlaneEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str
    task_id: str
    correlation_id: str
    causation_id: str | None = None
    event_type: str
    actor: str
    state_version: int = Field(ge=1)
    payload: dict[str, Any] = Field(default_factory=dict)
    target_entity_ids: list[str] = Field(default_factory=list)  # V2 Kinetic hook
    occurred_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class OutboxRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outbox_id: str
    idempotency_key: str
    topic: str
    aggregate_type: str
    aggregate_id: str
    ontology_version: str = ONTOLOGY_VERSION_V1
    payload: dict[str, Any] = Field(default_factory=dict)
    status: OutboxStatus = OutboxStatus.PENDING
    attempts: int = Field(ge=0, default=0)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    processed_at: datetime | None = None
