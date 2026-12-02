"""EffectiveCapabilities computation and provenance tracking (ADR-006, ADR-009)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from control_plane.domain.enums import Capability
from control_plane.runtimes.contracts import WorkerRuntime
from control_plane.tools.policy import Neo4jPolicyRule, ToolPolicyEngine
from control_plane.tools.registry import ToolRegistry


class EffectiveCapabilityReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    runtime_id: str
    capabilities: set[Capability] = Field(default_factory=set)
    provenance: dict[Capability, list[str]] = Field(default_factory=dict)
    denied_capabilities: set[Capability] = Field(default_factory=set)


def compute_effective_capabilities(
    *,
    runtime: WorkerRuntime,
    tool_registry: ToolRegistry,
    policy_engine: ToolPolicyEngine,
    neo4j_policies: list[Neo4jPolicyRule] | None = None,
) -> EffectiveCapabilityReport:
    """EffectiveCapabilities = (RuntimeNative U InjectedToolProviders) - PolicyDenied."""
    denied = policy_engine.resolve_denied_capabilities(neo4j_policies)
    provenance: dict[Capability, list[str]] = {}

    native_caps = runtime.capabilities().capabilities
    for cap in native_caps:
        if cap not in denied:
            provenance.setdefault(cap, []).append(f"runtime_native:{runtime.runtime_id()}")

    if runtime.capabilities().supports_tool_injection:
        injected = tool_registry.capability_provenance(neo4j_policies=neo4j_policies)
        for cap, sources in injected.items():
            if cap not in denied:
                provenance.setdefault(cap, []).extend(sources)

    return EffectiveCapabilityReport(
        runtime_id=runtime.runtime_id(),
        capabilities=set(provenance.keys()),
        provenance=provenance,
        denied_capabilities=denied,
    )
