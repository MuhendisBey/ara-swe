"""Structured work orders, findings, responses, and AgentMessage envelope (ADR-003, Addendum A.3)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from control_plane.domain.artifacts import ArtifactRef
from control_plane.domain.enums import AgentProfileName, MessageType, Verdict


class InvocationBudget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_tokens: int = Field(gt=0, default=60000)
    max_seconds: int = Field(gt=0, default=480)
    max_tool_calls: int = Field(gt=0, default=25)


class AgentMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message_id: str
    task_id: str
    correlation_id: str
    causation_id: str | None = None
    sender_profile: AgentProfileName
    recipient_profile: AgentProfileName
    message_type: MessageType
    objective: str
    context_refs: list[str] = Field(default_factory=list)
    artifact_refs: list[ArtifactRef] = Field(default_factory=list)
    requested_action: str
    budget: InvocationBudget = Field(default_factory=InvocationBudget)
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class FindingItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    finding_id: str
    severity: str  # info | warning | error | blocker
    summary: str
    file_path: str | None = None
    line: int | None = None
    evidence_artifact_ids: list[str] = Field(default_factory=list)


class WorkOrderPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    step_id: str
    acceptance_criteria: list[str] = Field(default_factory=list)
    target_files: list[str] = Field(default_factory=list)
    constraints: list[str] = Field(default_factory=list)


class QACheckResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    check_name: str
    verdict: Verdict
    summary: str
    command: str | None = None
    exit_code: int | None = None
    artifact_refs: list[ArtifactRef] = Field(default_factory=list)


class ReviewDecisionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Verdict
    summary: str
    findings: list[FindingItem] = Field(default_factory=list)
    iteration: int = Field(ge=1, default=1)
