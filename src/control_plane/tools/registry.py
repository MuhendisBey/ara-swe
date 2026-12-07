"""Portable ToolRegistry with duplicate-tool precedence, policy enforcement, and artifact offloading."""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, ConfigDict

from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.domain.enums import AgentProfileName, Capability
from control_plane.tools.contracts import (
    ToolDefinition,
    ToolExecutionContext,
    ToolProvider,
    ToolResult,
)
from control_plane.tools.policy import Neo4jPolicyRule, ToolPolicyEngine

_LARGE_PAYLOAD_KEYS = {"diff", "stdout", "stderr", "content", "output", "raw_output"}


class RegisteredTool(BaseModel):
    model_config = ConfigDict(extra="forbid")

    canonical_name: str
    provider_id: str
    source_kind: str  # "injected_provider" | "runtime_native"
    definition: ToolDefinition


class ToolRegistry:
    """Resolves healthy ToolProviders, enforces duplicate-tool precedence, and offloads large outputs (A6, A8)."""

    def __init__(
        self,
        policy_engine: ToolPolicyEngine | None = None,
        *,
        artifact_store: MinioArtifactStore | None = None,
        large_output_threshold_bytes: int = 4096,
    ) -> None:
        self._policy = policy_engine or ToolPolicyEngine()
        self._artifacts = artifact_store
        self._large_output_threshold_bytes = large_output_threshold_bytes
        self._providers: dict[str, tuple[ToolProvider, str]] = {}

    def register_provider(
        self,
        provider: ToolProvider,
        *,
        source_kind: str = "injected_provider",
    ) -> None:
        self._providers[provider.provider_id()] = (provider, source_kind)

    def get_provider(self, provider_id: str) -> ToolProvider | None:
        entry = self._providers.get(provider_id)
        return entry[0] if entry is not None else None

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
        result = provider.execute(entry.definition.name, typed_input, context)
        return self._maybe_offload_large_output(
            result,
            context,
            self_bounded=entry.definition.self_bounded_output,
        )

    def _maybe_offload_large_output(
        self,
        result: ToolResult,
        context: ToolExecutionContext,
        *,
        self_bounded: bool = False,
    ) -> ToolResult:
        if self_bounded or self._artifacts is None or not result.structured:
            return result
        serialized = json.dumps(result.structured, sort_keys=True)
        if len(serialized.encode("utf-8")) <= self._large_output_threshold_bytes:
            return result

        ref = self._artifacts.put_artifact(
            task_id=context.task_id,
            name=f"tool_{result.tool}_output.json",
            content=serialized,
            content_type="application/json",
            summary=f"Offloaded large output from {result.tool} ({len(serialized)} bytes)",
        )
        preserved: dict[str, Any] = {}
        for k, v in result.structured.items():
            if k in _LARGE_PAYLOAD_KEYS:
                continue
            if v is None or isinstance(v, (bool, int, float)) or (isinstance(v, str) and len(v) <= 256):
                preserved[k] = v

        refs = [*result.artifact_refs, ref]
        return result.model_copy(
            update={
                "artifact_refs": refs,
                "structured": {
                    **preserved,
                    "offloaded": True,
                    "artifact_id": ref.artifact_id,
                    "uri": ref.uri,
                    "sha256": ref.sha256,
                    "size_bytes": ref.size_bytes,
                    "preview": serialized[:256],
                    **(
                        {"tail_preview": serialized[-512:]}
                        if len(serialized) > 512
                        else {}
                    ),
                },
            }
        )
