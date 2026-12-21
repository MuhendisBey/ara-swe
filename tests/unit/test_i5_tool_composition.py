"""Unit tests for Increment I5: Tool Composition, Duplicate Precedence (A6), Policy Denial (A7), and Browser Injection (S12/A4/A5)."""

from __future__ import annotations

import pytest

from control_plane.config import ProfileConfig
from control_plane.domain import (
    AgentProfileName,
    Capability,
    CapabilityUnavailableError,
)
from control_plane.memory.contracts import ProviderHealth
from control_plane.runtimes.contracts import CancelResult
from control_plane.runtimes.router import RuntimeRouter
from control_plane.tools.contracts import ToolDefinition, ToolExecutionContext, ToolResult
from control_plane.tools.policy import ToolPolicyEngine
from control_plane.tools.providers.verification_tools import (
    HttpSmokeToolProvider,
    ObservabilityToolProvider,
    PlaywrightBrowserToolProvider,
)
from control_plane.tools.registry import ToolRegistry


class _FakeADKRuntime:
    def __init__(self, native_caps: set[Capability] | None = None) -> None:
        self._caps = native_caps or set()

    def runtime_id(self) -> str:
        return "adk_native"

    def health(self):
        from control_plane.runtimes.contracts import RuntimeHealth

        return RuntimeHealth(runtime_id="adk_native", healthy=True, is_programmatic=True)

    def capabilities(self):
        from control_plane.runtimes.contracts import RuntimeCapabilities

        return RuntimeCapabilities(
            runtime_id="adk_native",
            capabilities=self._caps,
            supports_tool_injection=True,
        )

    async def invoke(self, *args, **kwargs):  # pragma: no cover
        raise NotImplementedError

    async def resume(self, *args, **kwargs):  # pragma: no cover
        raise NotImplementedError

    async def cancel(self, invocation_id: str) -> CancelResult:  # pragma: no cover
        return CancelResult(target_id=invocation_id, cancelled=True)


class _DuplicateProvider:
    def __init__(self, pid: str) -> None:
        self._pid = pid

    def provider_id(self) -> str:
        return self._pid

    def health(self) -> ProviderHealth:
        return ProviderHealth(provider_id=self._pid, healthy=True)

    def capabilities(self) -> set[Capability]:
        return {Capability.HTTP}

    def tool_definitions(self, profile: AgentProfileName) -> list[ToolDefinition]:
        return [
            ToolDefinition(
                name="http_healthcheck",
                canonical_name="http_healthcheck",
                capability=Capability.HTTP,
                description="duplicate check",
            )
        ]

    def execute(self, tool_name: str, typed_input: dict, context: ToolExecutionContext) -> ToolResult:
        return ToolResult(tool=tool_name, status="ok", summary=f"from:{self._pid}")

    def cancel(self, tool_call_id: str) -> CancelResult:
        return CancelResult(target_id=tool_call_id, cancelled=False)


def test_a6_duplicate_tool_precedence_and_a7_yaml_denial() -> None:
    policy = ToolPolicyEngine(
        {
            "hard_ceiling": {
                "denied_capabilities": ["deployment"],
                "denied_tools": [],
                "duplicate_tool_precedence": ["injected_provider", "runtime_native"],
            }
        }
    )
    registry = ToolRegistry(policy)
    registry.register_provider(_DuplicateProvider("native_http"), source_kind="runtime_native")
    registry.register_provider(HttpSmokeToolProvider(), source_kind="injected_provider")

    resolved = registry.resolve_tools(AgentProfileName.PRODUCTION_VERIFIER)
    assert resolved["http_healthcheck"].provider_id == "http_smoke"
    assert resolved["http_healthcheck"].source_kind == "injected_provider"

    # A7: deployment capability removed when YAML denies deploy
    rt = _FakeADKRuntime(native_caps={Capability.DEPLOYMENT, Capability.SHELL})
    router = RuntimeRouter(runtimes={"adk_native": rt}, tool_registry=registry, policy_engine=policy)
    dep_cfg = ProfileConfig(
        profile=AgentProfileName.DEPLOYMENT,
        required_capabilities=[Capability.DEPLOYMENT, Capability.SHELL],
        ordered_candidates=["adk_native"],
    )
    with pytest.raises(CapabilityUnavailableError):
        router.select_runtime(dep_cfg)


def test_s12_a4_a5_browser_injection_and_unhealthy_rejection() -> None:
    policy = ToolPolicyEngine()
    registry = ToolRegistry(policy)
    registry.register_provider(HttpSmokeToolProvider(healthy=True))
    registry.register_provider(ObservabilityToolProvider(healthy=True))
    registry.register_provider(PlaywrightBrowserToolProvider(healthy=True))

    router = RuntimeRouter(
        runtimes={"adk_native": _FakeADKRuntime()},
        tool_registry=registry,
        policy_engine=policy,
    )
    ver_cfg = ProfileConfig(
        profile=AgentProfileName.PRODUCTION_VERIFIER,
        required_capabilities=[Capability.HTTP, Capability.BROWSER, Capability.OBSERVABILITY],
        ordered_candidates=["adk_native"],
    )
    decision = router.select_runtime(ver_cfg)
    assert decision.selected_runtime_id == "adk_native"
    assert "injected_provider:playwright_browser" in decision.capability_report.provenance[Capability.BROWSER]

    # A5: Unhealthy browser provider -> CAPABILITY_UNAVAILABLE
    unhealthy_reg = ToolRegistry(policy)
    unhealthy_reg.register_provider(HttpSmokeToolProvider(healthy=True))
    unhealthy_reg.register_provider(ObservabilityToolProvider(healthy=True))
    unhealthy_reg.register_provider(PlaywrightBrowserToolProvider(healthy=False))
    bad_router = RuntimeRouter(
        runtimes={"adk_native": _FakeADKRuntime()},
        tool_registry=unhealthy_reg,
        policy_engine=policy,
    )
    with pytest.raises(CapabilityUnavailableError):
        bad_router.select_runtime(ver_cfg)
