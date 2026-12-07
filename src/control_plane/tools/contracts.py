"""Portable ToolProvider contracts (ADR-009, ADR-015, Section 4 & Section 5.3)."""

from __future__ import annotations

from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from control_plane.domain.artifacts import ArtifactRef
from control_plane.domain.enums import AgentProfileName, Capability
from control_plane.memory.contracts import ProviderHealth
from control_plane.runtimes.contracts import CancelResult


class ToolDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    canonical_name: str
    capability: Capability
    description: str
    requires_idempotency_key: bool = False
    mutating: bool = False
    self_bounded_output: bool = False


class ToolExecutionContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str
    correlation_id: str
    actor_profile: AgentProfileName
    idempotency_key: str | None = None
    workspace_branch: str | None = None


class ToolResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool: str
    status: str  # "ok" | "error" | "denied"
    exit_code: int | None = None
    http_status: int | None = None
    duration_ms: int = Field(ge=0, default=0)
    summary: str
    retryable: bool = False
    structured: dict[str, Any] = Field(default_factory=dict)
    artifact_refs: list[ArtifactRef] = Field(default_factory=list)
    target_entity_ids: list[str] = Field(default_factory=list)  # V2 Kinetic hook


class ToolProvider(Protocol):
    def provider_id(self) -> str: ...

    def health(self) -> ProviderHealth: ...

    def capabilities(self) -> set[Capability]: ...

    def tool_definitions(self, profile: AgentProfileName) -> list[ToolDefinition]: ...

    def execute(
        self,
        tool_name: str,
        typed_input: dict[str, Any],
        context: ToolExecutionContext,
    ) -> ToolResult: ...

    def cancel(self, tool_call_id: str) -> CancelResult: ...
