"""Programmatic WorkerRuntime contracts and portable checkpoint schema (ADR-004, ADR-005, ADR-007)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from control_plane.domain.artifacts import ArtifactRef
from control_plane.domain.enums import (
    AgentProfileName,
    Capability,
    ResumeMode,
    RuntimeInvocationStatus,
    Verdict,
    WorkflowState,
)
from control_plane.domain.messages import (
    FindingItem,
    InvocationBudget,
    QACheckResult,
)
from control_plane.memory.contracts import MemoryCandidate, MemoryHit


class RuntimeHealth(BaseModel):
    model_config = ConfigDict(extra="forbid")

    runtime_id: str
    healthy: bool
    is_programmatic: bool = True
    reason: str = "ok"
    details: dict[str, Any] = Field(default_factory=dict)


class RuntimeCapabilities(BaseModel):
    model_config = ConfigDict(extra="forbid")

    runtime_id: str
    capabilities: set[Capability] = Field(default_factory=set)
    supports_warm_resume: bool = True
    supports_tool_injection: bool = True


class PortableCheckpoint(BaseModel):
    """Runtime-agnostic resume snapshot stored in PostgreSQL + Object Storage."""

    model_config = ConfigDict(extra="forbid")

    checkpoint_id: str
    task_id: str
    correlation_id: str
    state_version: int
    workflow_state: WorkflowState
    next_profile: AgentProfileName | None = None
    objective: str
    branch_name: str | None = None
    commits: list[str] = Field(default_factory=list)
    changed_files: list[str] = Field(default_factory=list)
    unresolved_findings: list[FindingItem] = Field(default_factory=list)
    artifact_refs: list[ArtifactRef] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class ContextPack(BaseModel):
    """Role-specific, token-budgeted context package built by Control Plane (never raw transcripts)."""

    model_config = ConfigDict(extra="forbid")

    task_id: str
    correlation_id: str
    target_profile: AgentProfileName
    workflow_state: WorkflowState
    objective: str
    acceptance_criteria: list[str] = Field(default_factory=list)
    repository_path: str
    branch_name: str | None = None
    changed_files: list[str] = Field(default_factory=list)
    modified_symbols: list[str] = Field(default_factory=list)
    unresolved_findings: list[FindingItem] = Field(default_factory=list)
    artifact_refs: list[ArtifactRef] = Field(default_factory=list)
    retrieved_knowledge: list[MemoryHit] = Field(default_factory=list)
    simulated_impact: list[dict[str, Any]] = Field(default_factory=list)
    checkpoint: PortableCheckpoint | None = None
    token_budget: int = Field(gt=0, default=60000)
    estimated_tokens: int = Field(ge=0, default=0)
    compacted: bool = False
    extra: dict[str, Any] = Field(default_factory=dict)


class AgentResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    invocation_id: str
    runtime_id: str
    runtime_session_id: str | None = None
    profile: AgentProfileName
    status: RuntimeInvocationStatus = RuntimeInvocationStatus.COMPLETED
    resume_mode_used: ResumeMode = ResumeMode.COLD
    summary: str
    verdict: Verdict = Verdict.PASS
    changed_files: list[str] = Field(default_factory=list)
    modified_symbols: list[str] = Field(default_factory=list)
    commits: list[str] = Field(default_factory=list)
    developer_tests: list[str] = Field(default_factory=list)
    qa_checks: list[QACheckResult] = Field(default_factory=list)
    findings: list[FindingItem] = Field(default_factory=list)
    artifact_refs: list[ArtifactRef] = Field(default_factory=list)
    memory_candidates: list[MemoryCandidate] = Field(default_factory=list)
    tokens_used: int = Field(ge=0, default=0)
    tool_calls_used: int = Field(ge=0, default=0)
    duration_ms: int = Field(ge=0, default=0)
    model_used: str | None = None
    model_escalated: bool = False
    structured_output: dict[str, Any] = Field(default_factory=dict)


class CancelResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_id: str
    cancelled: bool
    reason: str = ""


class WorkerRuntime(Protocol):
    def runtime_id(self) -> str: ...

    def health(self) -> RuntimeHealth: ...

    def capabilities(self) -> RuntimeCapabilities: ...

    async def invoke(
        self,
        profile: AgentProfileName,
        context_pack: ContextPack,
        budget: InvocationBudget,
        tools: list[Any] | None = None,
    ) -> AgentResult: ...

    async def resume(
        self,
        checkpoint: PortableCheckpoint,
        context_pack: ContextPack,
        budget: InvocationBudget,
        tools: list[Any] | None = None,
    ) -> AgentResult: ...

    async def cancel(self, invocation_id: str) -> CancelResult: ...
