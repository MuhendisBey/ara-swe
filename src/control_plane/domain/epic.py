"""Epic Planning & Autonomous Vertical-Slice Orchestration contracts (ADR-021)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from control_plane.domain.enums import DeploymentResultStatus, Verdict, WorkflowState
from control_plane.domain.urns import ScopeLevel


class ExtractedRule(BaseModel):
    """Invariant architectural constraint extracted from a master prompt into Neo4j."""

    model_config = ConfigDict(extra="forbid")

    rule_id: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    statement: str = Field(min_length=1)
    scope: ScopeLevel = ScopeLevel.L1_TEAM


class PlannedSlice(BaseModel):
    """Independently buildable and testable vertical slice within an EpicPlan."""

    model_config = ConfigDict(extra="forbid")

    slice_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    objective: str = Field(min_length=1)
    acceptance_criteria: list[str] = Field(min_length=2)
    dependencies: list[str] = Field(default_factory=list)
    estimated_files: list[str] = Field(default_factory=list)
    toolchain: str | None = None


class EpicPlan(BaseModel):
    """DAG of vertical slices and invariant rules produced by EpicPlanner."""

    model_config = ConfigDict(extra="forbid")

    epic_id: str = Field(min_length=1)
    repo_name: str = Field(min_length=1)
    detected_toolchain: str | None = None
    extracted_rules: list[ExtractedRule] = Field(default_factory=list)
    slices: list[PlannedSlice] = Field(min_length=1)


class SliceExecutionRecord(BaseModel):
    """Observed per-slice execution outcome, telemetry, and artifact verification."""

    model_config = ConfigDict(extra="forbid")

    slice_id: str
    task_id: str
    title: str
    workflow_state: WorkflowState
    state_version: int
    branch_name: str | None = None
    commits: list[str] = Field(default_factory=list)
    merge_commit: str | None = None
    changed_files: list[str] = Field(default_factory=list)
    qa_verdict: Verdict = Verdict.PENDING
    review_decision: Verdict = Verdict.PENDING
    deployment_result: DeploymentResultStatus = DeploymentResultStatus.PENDING
    verification_verdict: Verdict = Verdict.PENDING
    tokens_used: int = 0
    tool_calls: int = 0
    usage_telemetry: list[dict[str, Any]] = Field(default_factory=list)
    models_observed: list[dict[str, Any]] = Field(default_factory=list)
    artifacts_verified: int = 0


class EpicExecutionReport(BaseModel):
    """Consolidated report emitted by EpicOrchestrator."""

    model_config = ConfigDict(extra="forbid")

    epic_id: str
    repo_name: str
    repo_path: str
    overall_verdict: Verdict
    status: str
    bound_placeholders: list[str] = Field(default_factory=list)
    bindings_path: str | None = None
    plan_artifact_uri: str | None = None
    prompt_evidence_uri: str | None = None
    seeded_rule_urns: list[str] = Field(default_factory=list)
    execution_order: list[str] = Field(default_factory=list)
    slices: list[SliceExecutionRecord] = Field(default_factory=list)
    failed_slice_id: str | None = None
    total_tokens_used: int = 0
