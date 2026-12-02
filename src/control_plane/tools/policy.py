"""Tool policy enforcement and YAML Hard Ceiling precedence (ADR-009, ADR-015)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from control_plane.config import load_tool_policies
from control_plane.domain.enums import Capability
from control_plane.domain.errors import PolicyViolationError


class Neo4jPolicyRule(BaseModel):
    """Additive engineering constraint stored in Neo4j (can never relax YAML Hard Ceiling)."""

    model_config = ConfigDict(extra="forbid")

    policy_id: str
    tier: str = "local_rule"  # owner_binding | local_rule
    denied_capabilities: list[Capability] = Field(default_factory=list)
    allowed_capabilities: list[Capability] = Field(default_factory=list)
    denied_tools: list[str] = Field(default_factory=list)


class ToolPolicyEngine:
    """Enforces Hard Platform Policy (YAML) > Owner-Approved Binding Policy (Neo4j) > Local Rule (Neo4j)."""

    def __init__(self, yaml_policy: dict[str, Any] | None = None) -> None:
        raw = yaml_policy if yaml_policy is not None else load_tool_policies()
        ceiling = raw.get("hard_ceiling", {})
        self.denied_capabilities: set[Capability] = {
            Capability(c) for c in ceiling.get("denied_capabilities", [])
        }
        self.denied_tools: set[str] = set(ceiling.get("denied_tools", []))
        self.duplicate_tool_precedence: list[str] = list(
            ceiling.get("duplicate_tool_precedence", ["injected_provider", "runtime_native"])
        )
        self.require_idempotency_key: bool = bool(
            ceiling.get("require_idempotency_key_for_mutating_tools", True)
        )
        self.forbidden_command_patterns: list[str] = list(
            ceiling.get("forbidden_command_patterns", [])
        )
        self.protected_branches: set[str] = set(
            ceiling.get("protected_branches", ["main", "master"])
        )

    def resolve_denied_capabilities(
        self,
        neo4j_policies: list[Neo4jPolicyRule] | None = None,
    ) -> set[Capability]:
        """Compute effective denied capabilities; Neo4j rules are strictly additive (Scenario V5)."""
        effective_denied = set(self.denied_capabilities)
        for policy in neo4j_policies or []:
            # Reject any attempt by Neo4j policy to re-allow a YAML-denied capability
            illegal_relax = set(policy.allowed_capabilities) & self.denied_capabilities
            if illegal_relax:
                raise PolicyViolationError(
                    f"Neo4j policy {policy.policy_id!r} cannot relax YAML Hard Ceiling denied capabilities: {[c.value for c in illegal_relax]}",
                    details={"policy_id": policy.policy_id, "attempted_allow": [c.value for c in illegal_relax]},
                )
            effective_denied |= set(policy.denied_capabilities)
        return effective_denied

    def resolve_denied_tools(
        self,
        neo4j_policies: list[Neo4jPolicyRule] | None = None,
    ) -> set[str]:
        effective = set(self.denied_tools)
        for policy in neo4j_policies or []:
            effective |= set(policy.denied_tools)
        return effective

    def validate_tool_call(
        self,
        *,
        tool_name: str,
        capability: Capability,
        mutating: bool,
        idempotency_key: str | None,
        neo4j_policies: list[Neo4jPolicyRule] | None = None,
    ) -> None:
        denied_caps = self.resolve_denied_capabilities(neo4j_policies)
        denied_tools = self.resolve_denied_tools(neo4j_policies)
        if capability in denied_caps:
            raise PolicyViolationError(
                f"Capability {capability.value!r} denied by Hard Ceiling / Policy",
                details={"capability": capability.value, "tool": tool_name},
            )
        if tool_name in denied_tools:
            raise PolicyViolationError(
                f"Tool {tool_name!r} denied by Policy",
                details={"tool": tool_name},
            )
        if mutating and self.require_idempotency_key and not idempotency_key:
            raise PolicyViolationError(
                f"Mutating tool {tool_name!r} requires an idempotency_key (Section 4)",
                details={"tool": tool_name},
            )
