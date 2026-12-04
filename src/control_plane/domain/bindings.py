"""Install-Time Interface Binding contracts (ADR-017 / D35, ADR-020)."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from control_plane.domain.enums import Capability
from control_plane.domain.ontology import NodeLabel


class BindingSlotKind(StrEnum):
    NEO4J_ENTITY = "NEO4J_ENTITY"
    TOOL_CAPABILITY = "TOOL_CAPABILITY"
    PARAMETER = "PARAMETER"


class RequiredBindingSlot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slot_name: str = Field(min_length=1)
    kind: BindingSlotKind
    expected_label: NodeLabel | None = None
    expected_capability: Capability | None = None
    validation_pattern: str | None = None
    description: str = ""


class AbstractContract(BaseModel):
    model_config = ConfigDict(extra="forbid")

    statement: str = Field(min_length=1)
    ordered_steps: list[str] = Field(default_factory=list)
    verification_checks: list[str] = Field(default_factory=list)
    required_bindings: list[RequiredBindingSlot] = Field(default_factory=list)


class ConcreteBinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slot_name: str = Field(min_length=1)
    kind: BindingSlotKind
    target_urn: str | None = None
    target_capability: Capability | None = None
    target_tool_provider: str | None = None
    parameter_value: str | None = None


class LocalBindingManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    manifest_id: str
    bindings: dict[str, ConcreteBinding] = Field(default_factory=dict)
    validated_at: datetime | None = None
    is_valid: bool = False
    validation_errors: list[str] = Field(default_factory=list)

    def parameter_map(self) -> dict[str, str]:
        return {
            name: binding.parameter_value
            for name, binding in self.bindings.items()
            if binding.kind == BindingSlotKind.PARAMETER and binding.parameter_value is not None
        }
