"""Consolidated Acceptance Scenarios A1-A11 with structural invariant assertions."""

from __future__ import annotations

from pathlib import Path

import pytest

from control_plane.agents.supervisor import Supervisor
from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.config import load_profile_config
from control_plane.domain import (
    AgentProfileName,
    Capability,
    CapabilityUnavailableError,
    DelegationViolationError,
    RepositoryRef,
    TaskRequest,
    WorkflowState,
)
from control_plane.memory.contracts import ProviderHealth
from control_plane.memory.providers.neo4j_graph import Neo4jMemoryProvider
from control_plane.persistence.postgres_state import PostgresStateStore
from control_plane.retrieval.retrieval_api import RetrievalAPI
from control_plane.runtimes.adapters import AntigravityRuntime, CopilotRuntime
from control_plane.runtimes.adk_native import ADKNativeRuntime
from control_plane.runtimes.contracts import CancelResult
from control_plane.runtimes.router import RuntimeRouter
from control_plane.tools.contracts import ToolDefinition, ToolExecutionContext, ToolResult
from control_plane.tools.policy import ToolPolicyEngine
from control_plane.tools.providers.deployment_tools import ReleaseDeploymentToolProvider
from control_plane.tools.providers.verification_tools import (
    HttpSmokeToolProvider,
    ObservabilityToolProvider,
    PlaywrightBrowserToolProvider,
)
from control_plane.tools.registry import ToolRegistry
from tests.scenarios.conftest import assert_a_series_invariants, init_synthetic_repo


async def test_a01_a02_adk_native_only_and_antigravity_unavailable(
    clean_postgres: PostgresStateStore,
    clean_neo4j,
    minio_store: MinioArtifactStore,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "a01"
    commit = init_synthetic_repo(repo)
    provider = Neo4jMemoryProvider(clean_neo4j)
    ag_down = AntigravityRuntime(sdk_available=False)
    sup = Supervisor(
        pg_store=clean_postgres,
        neo4j_provider=provider,
        retrieval_api=RetrievalAPI(clean_neo4j, provider),
        artifact_store=minio_store,
        external_runtimes={"antigravity": ag_down},
        extra_tool_providers=[
            ReleaseDeploymentToolProvider(),
            HttpSmokeToolProvider(),
            PlaywrightBrowserToolProvider(),
            ObservabilityToolProvider(),
        ],
    )
    res = await sup.run_full_lifecycle(
        TaskRequest(objective="A1/A2 native end-to-end", repository_ref=RepositoryRef(repo_name="a01", repo_path=str(repo), commit_sha=commit)),
        task_id="scen-a01",
        planned_edits={"src/svc/math_api.py": "def add(a: int, b: int) -> int:\n    return a + b\n\ndef a1() -> int:\n    return 1\n"},
    )
    assert res.execution.current_state == WorkflowState.COMPLETED
    assert_a_series_invariants(clean_postgres, minio_store, "scen-a01")


def test_a03_a04_a05_a06_a07_runtime_and_tool_composition() -> None:
    # A3: VS Code Copilot only -> unavailable
    copilot = CopilotRuntime(sdk_or_cli_available=False, vscode_extension_only=True)
    assert copilot.health().is_programmatic is False

    # A4 & A5: Playwright healthy vs unhealthy
    policy = ToolPolicyEngine()
    reg_ok = ToolRegistry(policy)
    reg_ok.register_provider(HttpSmokeToolProvider())
    reg_ok.register_provider(PlaywrightBrowserToolProvider(healthy=True))
    reg_ok.register_provider(ObservabilityToolProvider())
    router_ok = RuntimeRouter(
        runtimes={"copilot": copilot, "adk_native": ADKNativeRuntime(reg_ok)},
        tool_registry=reg_ok,
        policy_engine=policy,
    )
    ver_cfg = load_profile_config(AgentProfileName.PRODUCTION_VERIFIER)
    d_ok = router_ok.select_runtime(ver_cfg)
    assert Capability.BROWSER in d_ok.capability_report.capabilities
    assert "injected_provider:playwright_browser" in d_ok.capability_report.provenance[Capability.BROWSER]

    reg_bad = ToolRegistry(policy)
    reg_bad.register_provider(HttpSmokeToolProvider())
    reg_bad.register_provider(PlaywrightBrowserToolProvider(healthy=False))
    reg_bad.register_provider(ObservabilityToolProvider())
    router_bad = RuntimeRouter(
        runtimes={"adk_native": ADKNativeRuntime(reg_bad)},
        tool_registry=reg_bad,
        policy_engine=policy,
    )
    with pytest.raises(CapabilityUnavailableError):
        router_bad.select_runtime(ver_cfg)

    # A6: Native vs injected canonical tool precedence -> no duplicate registration
    class _NativeDup:
        def provider_id(self) -> str:
            return "native_dup"

        def health(self) -> ProviderHealth:
            return ProviderHealth(provider_id="native_dup", healthy=True)

        def capabilities(self) -> set[Capability]:
            return {Capability.HTTP}

        def tool_definitions(self, profile: AgentProfileName) -> list[ToolDefinition]:
            return [ToolDefinition(name="http_healthcheck", canonical_name="http_healthcheck", capability=Capability.HTTP, description="dup")]

        def execute(self, tool_name: str, typed_input: dict, context: ToolExecutionContext) -> ToolResult:
            return ToolResult(tool=tool_name, status="ok", summary="native")

        def cancel(self, tool_call_id: str) -> CancelResult:
            return CancelResult(target_id=tool_call_id, cancelled=False)

    reg_ok.register_provider(_NativeDup(), source_kind="runtime_native")
    resolved = reg_ok.resolve_tools(AgentProfileName.PRODUCTION_VERIFIER)
    assert resolved["http_healthcheck"].provider_id == "http_smoke"

    # A7: YAML policy denies deploy
    deny_policy = ToolPolicyEngine({"hard_ceiling": {"denied_capabilities": ["deployment"], "denied_tools": []}})
    reg_deny = ToolRegistry(deny_policy)
    reg_deny.register_provider(ReleaseDeploymentToolProvider())
    assert Capability.DEPLOYMENT not in reg_deny.capability_provenance()


def test_a08_large_output_persisted_to_minio_with_compact_result(minio_store: MinioArtifactStore) -> None:
    class _BigProvider:
        def provider_id(self) -> str:
            return "big_provider"

        def health(self) -> ProviderHealth:
            return ProviderHealth(provider_id="big_provider", healthy=True)

        def capabilities(self) -> set[Capability]:
            return {Capability.OBSERVABILITY}

        def tool_definitions(self, profile: AgentProfileName) -> list[ToolDefinition]:
            return [ToolDefinition(name="big_tool", canonical_name="big_tool", capability=Capability.OBSERVABILITY, description="big")]

        def execute(self, tool_name: str, typed_input: dict, context: ToolExecutionContext) -> ToolResult:
            return ToolResult(tool=tool_name, status="ok", summary="big", structured={"blob": "x" * 6000})

        def cancel(self, tool_call_id: str) -> CancelResult:
            return CancelResult(target_id=tool_call_id, cancelled=False)

    reg = ToolRegistry(artifact_store=minio_store, large_output_threshold_bytes=1024)
    reg.register_provider(_BigProvider())
    res = reg.execute(
        "big_tool",
        {},
        ToolExecutionContext(task_id="scen-a08", correlation_id="c-a08", actor_profile=AgentProfileName.PRODUCTION_VERIFIER),
    )
    assert res.structured["offloaded"] is True
    assert len(res.artifact_refs) == 1
    assert len(minio_store.get_artifact_bytes(res.artifact_refs[0])) > 1024


async def test_a09_a10_a11_ide_close_midtask_failover_and_depth_3_rejection(
    clean_postgres: PostgresStateStore,
    clean_neo4j,
    minio_store: MinioArtifactStore,
    tmp_path: Path,
) -> None:
    provider = Neo4jMemoryProvider(clean_neo4j)

    # A9: IDE closes -> Antigravity continues
    repo9 = tmp_path / "a09"
    c9 = init_synthetic_repo(repo9)
    sup9 = Supervisor(
        pg_store=clean_postgres,
        neo4j_provider=provider,
        retrieval_api=RetrievalAPI(clean_neo4j, provider),
        artifact_store=minio_store,
        external_runtimes={"antigravity": AntigravityRuntime(sdk_available=True, ide_closed=True)},
    )
    r9 = await sup9.run_to_approval(
        TaskRequest(objective="A9 IDE closed", repository_ref=RepositoryRef(repo_name="a09", repo_path=str(repo9), commit_sha=c9)),
        task_id="scen-a09",
        planned_edits={"src/svc/math_api.py": "def add(a: int, b: int) -> int:\n    return a + b\n\ndef a9() -> int:\n    return 9\n"},
    )
    assert r9.execution.current_state == WorkflowState.APPROVED
    assert_a_series_invariants(clean_postgres, minio_store, "scen-a09")

    # A10: Runtime fails mid-task -> compact cross-runtime resume
    repo10 = tmp_path / "a10"
    c10 = init_synthetic_repo(repo10)
    sup10 = Supervisor(
        pg_store=clean_postgres,
        neo4j_provider=provider,
        retrieval_api=RetrievalAPI(clean_neo4j, provider),
        artifact_store=minio_store,
        external_runtimes={"antigravity": AntigravityRuntime(sdk_available=True, fail_mid_task=True)},
    )
    r10 = await sup10.run_to_approval(
        TaskRequest(objective="A10 midtask resume", repository_ref=RepositoryRef(repo_name="a10", repo_path=str(repo10), commit_sha=c10)),
        task_id="scen-a10",
        planned_edits={"src/svc/math_api.py": "def add(a: int, b: int) -> int:\n    return a + b\n\ndef a10() -> int:\n    return 10\n"},
    )
    assert r10.execution.current_state == WorkflowState.APPROVED
    assert_a_series_invariants(clean_postgres, minio_store, "scen-a10")

    # A11: Depth-3 child rejected
    with pytest.raises(DelegationViolationError):
        await sup10.spawn_specialist(
            "scen-a10",
            parent_invocation_id="inv-d2",
            parent_profile=AgentProfileName.DEVELOPER,
            parent_depth=2,
            specialist_profile=AgentProfileName.DEBUGGER,
            objective="Depth 3 rejected",
        )
