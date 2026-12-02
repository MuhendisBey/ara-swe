"""Portable ToolRegistry with duplicate-tool precedence and policy enforcement (ADR-009, ADR-015)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict

from control_plane.domain.enums import AgentProfileName, Capability
from control_plane.tools.contracts import (
    ToolDefinition,
    ToolExecutionContext,
    ToolProvider,
    ToolResult,
)
from control_plane.tools.policy import Neo4jPolicyRule, ToolPolicyEngine


class RegisteredTool(BaseModel):
    model_config = ConfigDict(extra="forbid")

    canonical_name: str
    provider_id: str
    source_kind: str  # "injected_provider" | "runtime_native"
    definition: ToolDefinition


class ToolRegistry:
    """Resolves healthy ToolProviders, enforces duplicate-tool precedence, and gates tool execution."""

    def __init__(self, policy_engine: ToolPolicyEngine | None = None) -> None:
        self._policy = policy_engine or ToolPolicyEngine()
        self._providers: dict[str, tuple[ToolProvider, str]] = {}

    def register_provider(
        self,
        provider: ToolProvider,
        *,
        source_kind: str = "injected_provider",
    ) -> None:
        self._providers[provider.provider_id()] = (provider, source_kind)

    def healthy_providers(self) -> list[tuple[ToolProvider, str]]:
        return [
            (prov, kind)
            for prov, kind in self._providers.values()
            if prov.health().healthy
        ]

    def resolve_tools(
        self,
        profile: AgentProfileName,
        *,
        neo4j_policies: list[Neo4jPolicyRule] | None = None,
    ) -> dict[str, RegisteredTool]:
        denied_caps = self._policy.resolve_denied_capabilities(neo4j_policies)
        denied_tools = self._policy.resolve_denied_tools(neo4j_policies)
        precedence = self._policy.duplicate_tool_precedence
        rank_map = {kind: idx for idx, kind in enumerate(precedence)}

        resolved: dict[str, RegisteredTool] = {}
        for provider, source_kind in self.healthy_providers():
            for tool_def in provider.tool_definitions(profile):
                if tool_def.capability in denied_caps or tool_def.canonical_name in denied_tools:
                    continue
                candidate = RegisteredTool(
                    canonical_name=tool_def.canonical_name,
                    provider_id=provider.provider_id(),
                    source_kind=source_kind,
                    definition=tool_def,
                )
                existing = resolved.get(tool_def.canonical_name)
                if existing is None:
                    resolved[tool_def.canonical_name] = candidate
                else:
                    # Deterministic duplicate-tool precedence (Scenario A6)
                    if rank_map.get(source_kind, 99) < rank_map.get(existing.source_kind, 99):
                        resolved[tool_def.canonical_name] = candidate
        return resolved

    def capability_provenance(
        self,
        *,
        neo4j_policies: list[Neo4jPolicyRule] | None = None,
    ) -> dict[Capability, list[str]]:
        denied_caps = self._policy.resolve_denied_capabilities(neo4j_policies)
        provenance: dict[Capability, list[str]] = {}
        for provider, source_kind in self.healthy_providers():
            for cap in provider.capabilities():
                if cap in denied_caps:
                    continue
                provenance.setdefault(cap, []).append(f"{source_kind}:{provider.provider_id()}")
        return provenance

    def execute(
        self,
        canonical_name: str,
        typed_input: dict[str, Any],
        context: ToolExecutionContext,
        *,
        neo4j_policies: list[Neo4jPolicyRule] | None = None,
    ) -> ToolResult:
        resolved = self.resolve_tools(context.actor_profile, neo4j_policies=neo4j_policies)
        entry = resolved.get(canonical_name)
        if entry is None:
            return ToolResult(
                tool=canonical_name,
                status="denied",
                summary=f"Tool {canonical_name!r} not available or denied for {context.actor_profile.value}",
            )
        self._policy.validate_tool_call(
            tool_name=entry.canonical_name,
            capability=entry.definition.capability,
            mutating=entry.definition.mutating,
            idempotency_key=context.idempotency_key,
            neo4j_policies=neo4j_policies,
        )
        provider, _ = self._providers[entry.provider_id]
        return provider.execute(entry.definition.name, typed_input, context)
