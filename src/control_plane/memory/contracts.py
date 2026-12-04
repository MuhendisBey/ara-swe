"""Memory contracts and MemoryProvider port (ADR-010, ADR-011, ADR-012, ADR-017)."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from control_plane.domain.artifacts import ArtifactRef
from control_plane.domain.bindings import AbstractContract, LocalBindingManifest
from control_plane.domain.ontology import ONTOLOGY_VERSION_V1
from control_plane.domain.urns import (
    Classification,
    ConflictStatus,
    ScopeLevel,
    Shareability,
)


class MemoryStatus(StrEnum):
    CANDIDATE = "CANDIDATE"
    CORROBORATED = "CORROBORATED"
    VALIDATED = "VALIDATED"
    PROMOTED = "PROMOTED"
    ACTIVE = "ACTIVE"
    STALE = "STALE"
    SUPERSEDED = "SUPERSEDED"
    REJECTED = "REJECTED"
    DEPRECATED = "DEPRECATED"
    RECALLED = "RECALLED"  # V2 Apollo hook


class MemoryType(StrEnum):
    LESSON = "Lesson"
    RULE = "Rule"
    PROCEDURE = "Procedure"
    INCIDENT = "Incident"
    OBSERVATION = "Observation"
    FAILURE = "Failure"


class AutomationLevel(StrEnum):
    SKILL_PROCEDURE = "skill_procedure"
    DETERMINISTIC_SCRIPT = "deterministic_script"
    CI_ENFORCED = "ci_enforced"


class MemoryProvenance(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_profile: str
    runtime_id: str
    task_id: str
    publisher_id: str = "local-team-node"


class RepositoryValidity(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repository: str
    branch: str = "main"
    commit: str
    files: list[str] = Field(default_factory=list)
    symbols: list[str] = Field(default_factory=list)
    observed_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    valid_from: datetime = Field(default_factory=lambda: datetime.now(UTC))
    valid_until: datetime | None = None


class EvidenceRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    evidence_id: str
    uri: str
    sha256: str = Field(min_length=64, max_length=64)
    summary: str
    kind: str = "artifact"

    @classmethod
    def from_artifact(cls, artifact: ArtifactRef, *, kind: str = "artifact") -> EvidenceRef:
        return cls(
            evidence_id=artifact.artifact_id,
            uri=artifact.uri,
            sha256=artifact.sha256,
            summary=artifact.summary,
            kind=kind,
        )


class MemoryEntry(BaseModel):
    """Canonical Federated-Ready MemoryEntry backed by Neo4j (Addendum A.4 & ADR-012)."""

    model_config = ConfigDict(extra="forbid")

    memory_id: str  # urn:kfabric:<org>:<domain>:<team>:<type>:<ulid>
    scope_type: ScopeLevel = ScopeLevel.L1_TEAM
    scope_id: str
    type: MemoryType = MemoryType.LESSON
    name: str = ""
    statement: str
    summary: str
    provenance: MemoryProvenance
    evidence_refs: list[EvidenceRef] = Field(default_factory=list)
    validity: RepositoryValidity
    confidence: float = Field(ge=0.0, le=1.0, default=0.7)
    status: MemoryStatus = MemoryStatus.CANDIDATE
    shareability: Shareability = Shareability.LOCAL_ONLY
    classification: Classification = Classification.INTERNAL
    ontology_version: str = ONTOLOGY_VERSION_V1
    automation_level: AutomationLevel | None = None
    conflict_status: ConflictStatus = ConflictStatus.CONSISTENT
    supersedes: str | None = None
    superseded_by: str | None = None
    contradicted_by: list[str] = Field(default_factory=list)
    applies_to_urns: list[str] = Field(default_factory=list)
    abstract_contract: AbstractContract | None = None
    local_binding_manifest: LocalBindingManifest | None = None
    automation_level: AutomationLevel | None = None
    binding_valid: bool = True
    embedding_model: str | None = None
    embedding_version: str | None = None
    historical_utility: float = Field(ge=0.0, le=1.0, default=0.5)
    # V2 passive hooks (Section 5)
    markings: list[str] = Field(default_factory=list)
    release_channel: str | None = None


class MemoryCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_id: str
    statement: str
    summary: str = ""
    type: MemoryType = MemoryType.LESSON
    proposed_scope: ScopeLevel = ScopeLevel.L1_TEAM
    scope_id: str = "default"
    producer_profile: str
    runtime_id: str
    source_session_id: str | None = None
    task_id: str
    evidence_refs: list[EvidenceRef] = Field(default_factory=list)
    repository_validity: RepositoryValidity
    confidence: float = Field(ge=0.0, le=1.0, default=0.5)
    proposed_expiration: datetime | None = None
    conflicts_with: list[str] = Field(default_factory=list)
    required_validation: list[str] = Field(default_factory=list)
    applies_to_urns: list[str] = Field(default_factory=list)
    abstract_contract: AbstractContract | None = None
    local_binding_manifest: LocalBindingManifest | None = None
    automation_level: AutomationLevel | None = None


class MemoryQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query_text: str
    org: str = "default-org"
    allowed_scopes: list[ScopeLevel] = Field(
        default_factory=lambda: [ScopeLevel.L0_EXECUTION, ScopeLevel.L1_TEAM]
    )
    repository: str | None = None
    current_commit: str | None = None
    changed_files: list[str] = Field(default_factory=list)
    deny_unvalidated_lessons: bool = True
    limit: int = Field(ge=1, le=50, default=10)


class MemoryHit(BaseModel):
    """Authority- and provenance-aware retrieval item (ADR-012)."""

    model_config = ConfigDict(extra="forbid")

    entry: MemoryEntry
    score: float
    authority_level: str
    source_scope: ScopeLevel
    publisher_id: str
    provenance_refs: list[str] = Field(default_factory=list)
    is_stale: bool = False
    staleness_reason: str | None = None
    impact_tag: str | None = None


class MemoryWriteResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    memory_id: str
    status: MemoryStatus
    written: bool
    reason: str = ""


class ProviderHealth(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_id: str
    healthy: bool
    message: str = "ok"
    details: dict[str, Any] = Field(default_factory=dict)


class MemoryProvider(Protocol):
    def store(self, candidate_or_entry: MemoryCandidate | MemoryEntry) -> MemoryWriteResult: ...

    def search(self, query: MemoryQuery) -> list[MemoryHit]: ...

    def invalidate(self, memory_id: str, reason: str) -> bool: ...

    def supersede(self, old_id: str, new_entry: MemoryEntry) -> MemoryWriteResult: ...

    def compact(self, scope: str) -> int: ...

    def health(self) -> ProviderHealth: ...
