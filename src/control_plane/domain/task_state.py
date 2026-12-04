"""Canonical TaskState schema matching Addendum A.2, D01–D36, and passive V2 hooks."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from control_plane.domain.artifacts import ArtifactManifest
from control_plane.domain.enums import (
    AgentProfileName,
    DeploymentResultStatus,
    ResumeMode,
    RuntimeInvocationStatus,
    Verdict,
    WorkflowState,
)
from control_plane.domain.events import ControlPlaneEvent
from control_plane.domain.messages import FindingItem, QACheckResult


class TaskIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str
    correlation_id: str
    version: int = Field(ge=1, default=1)


class RepositoryRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    org: str = "default-org"
    domain: str = "software-engineering"
    team: str = "core-platform"
    repo_name: str
    repo_path: str
    base_branch: str = "main"
    commit_sha: str | None = None
    bootstrap_if_empty: bool = True
    toolchain: str | None = None


class TaskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    objective: str
    acceptance_criteria: list[str] = Field(default_factory=list)
    repository_ref: RepositoryRef
    metadata: dict[str, Any] = Field(default_factory=dict)


class PlanStep(BaseModel):
    model_config = ConfigDict(extra="forbid")

    step_id: str
    profile: AgentProfileName
    objective: str
    dependencies: list[str] = Field(default_factory=list)
    status: str = "PENDING"


class TaskPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    steps: list[PlanStep] = Field(default_factory=list)
    dependencies: dict[str, list[str]] = Field(default_factory=dict)
    selected_profiles: list[AgentProfileName] = Field(default_factory=list)
    risk: str = "LOW"


class ActiveInvocation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    invocation_id: str
    profile: AgentProfileName
    runtime_id: str
    parent_invocation_id: str | None = None
    depth: int = Field(ge=0, le=2, default=0)
    started_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class TaskExecution(BaseModel):
    model_config = ConfigDict(extra="forbid")

    current_state: WorkflowState = WorkflowState.RECEIVED
    active_invocations: list[ActiveInvocation] = Field(default_factory=list)
    attempt_counters: dict[str, int] = Field(default_factory=dict)


class TaskImplementation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    branch_name: str | None = None
    commits: list[str] = Field(default_factory=list)
    changed_files: list[str] = Field(default_factory=list)
    modified_symbols: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    developer_tests: list[str] = Field(default_factory=list)


class TaskQA(BaseModel):
    model_config = ConfigDict(extra="forbid")

    checks: list[QACheckResult] = Field(default_factory=list)
    findings: list[FindingItem] = Field(default_factory=list)
    verdict: Verdict = Verdict.PENDING


class TaskReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    findings: list[FindingItem] = Field(default_factory=list)
    decision: Verdict = Verdict.PENDING
    iteration: int = Field(ge=0, default=0)


class TaskDeployment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    artifact_version: str | None = None
    environment: str = "local"
    result: DeploymentResultStatus = DeploymentResultStatus.PENDING
    release_channel: str | None = None  # V2 Apollo hook


class TaskVerification(BaseModel):
    model_config = ConfigDict(extra="forbid")

    smoke_tests: list[QACheckResult] = Field(default_factory=list)
    telemetry_checks: list[dict[str, Any]] = Field(default_factory=list)
    verdict: Verdict = Verdict.PENDING


class TaskBudgets(BaseModel):
    """D06 operational budget counters & caps."""

    model_config = ConfigDict(extra="forbid")

    tokens_used: int = Field(ge=0, default=0)
    max_tokens: int = Field(gt=0, default=200000)
    wall_time_seconds: float = Field(ge=0.0, default=0.0)
    max_wall_time_seconds: int = Field(gt=0, default=3600)
    child_count: int = Field(ge=0, default=0)
    max_total_agents: int = Field(gt=0, default=12)
    tool_calls: int = Field(ge=0, default=0)
    max_tool_calls_per_child: int = Field(gt=0, default=25)
    compaction_triggered: bool = False


class TaskAudit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    events: list[ControlPlaneEvent] = Field(default_factory=list)


class RuntimeInvocationState(BaseModel):
    """Portable runtime session & checkpoint tracking (ADR-007 & ADR-008 telemetry fields)."""

    model_config = ConfigDict(extra="forbid")

    runtime_id: str | None = None
    runtime_session_id: str | None = None  # Opaque session identifier
    resume_mode: ResumeMode = ResumeMode.COLD
    status: RuntimeInvocationStatus = RuntimeInvocationStatus.ACTIVE
    context_tokens_reported: int | None = None
    runtime_compactions: int = Field(ge=0, default=0)
    last_checkpoint_event: str | None = None
    portable_checkpoint_ref: str | None = None
    # ADR-008 passive telemetry fields ONLY (zero scoring logic in V1)
    telemetry_latency_ms: int | None = None
    telemetry_cost_usd: float | None = None


class TaskState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    identity: TaskIdentity
    request: TaskRequest
    plan: TaskPlan = Field(default_factory=TaskPlan)
    execution: TaskExecution = Field(default_factory=TaskExecution)
    implementation: TaskImplementation = Field(default_factory=TaskImplementation)
    qa: TaskQA = Field(default_factory=TaskQA)
    review: TaskReview = Field(default_factory=TaskReview)
    deployment: TaskDeployment = Field(default_factory=TaskDeployment)
    verification: TaskVerification = Field(default_factory=TaskVerification)
    budgets: TaskBudgets = Field(default_factory=TaskBudgets)
    artifacts: ArtifactManifest = Field(default_factory=ArtifactManifest)
    audit: TaskAudit = Field(default_factory=TaskAudit)
    runtime_invocation: RuntimeInvocationState = Field(default_factory=RuntimeInvocationState)
