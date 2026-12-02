"""Deterministic RuntimeRouter (ADR-005, ADR-006, D14)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from control_plane.config import ProfileConfig, load_runtime_policies
from control_plane.domain.errors import CapabilityUnavailableError
from control_plane.runtimes.capability_registry import (
    EffectiveCapabilityReport,
    compute_effective_capabilities,
)
from control_plane.runtimes.contracts import WorkerRuntime
from control_plane.tools.policy import Neo4jPolicyRule, ToolPolicyEngine
from control_plane.tools.registry import ToolRegistry


class RoutingDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile: str
    selected_runtime_id: str
    capability_report: EffectiveCapabilityReport
    rejected_candidates: dict[str, str] = Field(default_factory=dict)
    fallback_used: bool = False


class RuntimeRouter:
    """Strictly deterministic V1 router (zero runtime scoring per ADR-008)."""

    def __init__(
        self,
        *,
        runtimes: dict[str, WorkerRuntime],
        tool_registry: ToolRegistry,
        policy_engine: ToolPolicyEngine | None = None,
        denied_runtimes: set[str] | None = None,
    ) -> None:
        self._runtimes = dict(runtimes)
        self._tool_registry = tool_registry
        self._policy_engine = policy_engine or ToolPolicyEngine()
        rt_policy = load_runtime_policies().get("hard_ceiling", {})
        self._denied_runtimes = set(denied_runtimes or set()) | set(
            rt_policy.get("denied_runtimes", [])
        )

    def select_runtime(
        self,
        profile_config: ProfileConfig,
        *,
        neo4j_policies: list[Neo4jPolicyRule] | None = None,
    ) -> RoutingDecision:
        rejected: dict[str, str] = {}
        required = set(profile_config.required_capabilities)
        candidates = list(profile_config.ordered_candidates)
        if "adk_native" not in candidates:
            candidates.append("adk_native")

        for idx, rt_id in enumerate(candidates):
            runtime = self._runtimes.get(rt_id)
            if runtime is None:
                rejected[rt_id] = "not_registered"
                continue
            if rt_id in self._denied_runtimes:
                rejected[rt_id] = "denied_by_runtime_policy"
                continue
            health = runtime.health()
            if not health.is_programmatic:
                rejected[rt_id] = f"non_programmatic_surface:{health.reason}"
                continue
            if not health.healthy:
                rejected[rt_id] = f"unhealthy:{health.reason}"
                continue

            report = compute_effective_capabilities(
                runtime=runtime,
                tool_registry=self._tool_registry,
                policy_engine=self._policy_engine,
                neo4j_policies=neo4j_policies,
            )
            missing = required - report.capabilities
            if missing:
                rejected[rt_id] = f"missing_capabilities:{sorted(c.value for c in missing)}"
                continue

            return RoutingDecision(
                profile=profile_config.profile.value,
                selected_runtime_id=rt_id,
                capability_report=report,
                rejected_candidates=rejected,
                fallback_used=(rt_id == "adk_native" and idx > 0),
            )

        raise CapabilityUnavailableError(
            f"CAPABILITY_UNAVAILABLE for profile {profile_config.profile.value}: no healthy runtime satisfies {[c.value for c in required]}",
            details={"profile": profile_config.profile.value, "rejected": rejected},
        )
