"""Unit tests for Increment I3: State Machine, RuntimeRouter, Policy Ceiling (V5), and LocalBranchWorkspace (V6)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from control_plane.config import ProfileConfig
from control_plane.domain import (
    AgentProfileName,
    Capability,
    CapabilityUnavailableError,
    InvalidStateTransitionError,
    PolicyViolationError,
    WorkflowState,
    WorkspaceSecurityError,
)
from control_plane.orchestration.state_machine import WorkflowStateMachine
from control_plane.runtimes.contracts import (
    AgentResult,
    CancelResult,
    ContextPack,
    PortableCheckpoint,
    RuntimeCapabilities,
    RuntimeHealth,
)
from control_plane.runtimes.router import RuntimeRouter
from control_plane.tools.policy import Neo4jPolicyRule, ToolPolicyEngine
from control_plane.tools.providers.filesystem import FilesystemToolProvider
from control_plane.tools.providers.git_tools import GitToolProvider
from control_plane.tools.providers.shell_build_test import ShellBuildTestToolProvider
from control_plane.tools.registry import ToolRegistry
from control_plane.tools.workspace import LocalBranchWorkspace


class _StubRuntime:
    def __init__(self, rt_id: str, *, healthy: bool = True, programmatic: bool = True) -> None:
        self._id = rt_id
        self._healthy = healthy
        self._programmatic = programmatic

    def runtime_id(self) -> str:
        return self._id

    def health(self) -> RuntimeHealth:
        return RuntimeHealth(
            runtime_id=self._id,
            healthy=self._healthy,
            is_programmatic=self._programmatic,
            reason="ok" if self._healthy else "down",
        )

    def capabilities(self) -> RuntimeCapabilities:
        return RuntimeCapabilities(runtime_id=self._id, capabilities=set(), supports_tool_injection=True)

    async def invoke(self, profile, context_pack: ContextPack, budget, tools=None) -> AgentResult:  # pragma: no cover
        raise NotImplementedError

    async def resume(self, checkpoint: PortableCheckpoint, context_pack: ContextPack, budget, tools=None) -> AgentResult:  # pragma: no cover
        raise NotImplementedError

    async def cancel(self, invocation_id: str) -> CancelResult:  # pragma: no cover
        return CancelResult(target_id=invocation_id, cancelled=True)


def _create_git_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "add", "-A"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "init"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True).strip()


def test_workflow_state_machine_transitions() -> None:
    WorkflowStateMachine.assert_transition(WorkflowState.RECEIVED, WorkflowState.PLANNED)
    WorkflowStateMachine.assert_transition(WorkflowState.REVIEWING, WorkflowState.APPROVED)
    with pytest.raises(InvalidStateTransitionError):
        WorkflowStateMachine.assert_transition(WorkflowState.RECEIVED, WorkflowState.APPROVED)


def test_v5_hard_ceiling_precedence_yaml_over_neo4j() -> None:
    yaml_cfg = {
        "hard_ceiling": {
            "denied_capabilities": ["deployment"],
            "denied_tools": [],
            "duplicate_tool_precedence": ["injected_provider", "runtime_native"],
            "require_idempotency_key_for_mutating_tools": True,
        }
    }
    engine = ToolPolicyEngine(yaml_cfg)

    # Neo4j policy attempting to allow YAML-denied 'deployment' must be rejected (V5)
    malicious_or_stale_rule = Neo4jPolicyRule(
        policy_id="urn:kfabric:acme:eng:core:policy:01ARZ3NDEKTSV4RRFFQ69G5FAV",
        tier="owner_binding",
        allowed_capabilities=[Capability.DEPLOYMENT],
    )
    with pytest.raises(PolicyViolationError):
        engine.resolve_denied_capabilities([malicious_or_stale_rule])

    # Additive Neo4j denial IS allowed
    additive_rule = Neo4jPolicyRule(
        policy_id="urn:kfabric:acme:eng:core:rule:01ARZ3NDEKTSV4RRFFQ69G5FAW",
        tier="local_rule",
        denied_capabilities=[Capability.BROWSER],
    )
    denied = engine.resolve_denied_capabilities([additive_rule])
    assert {Capability.DEPLOYMENT, Capability.BROWSER} <= denied


def test_v6_local_branch_workspace_isolation_and_path_jail(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    main_head_before = _create_git_repo(repo_dir)
    outside_file = tmp_path / "secret.txt"
    outside_file.write_text("top-secret", encoding="utf-8")

    ws = LocalBranchWorkspace(repo_dir, task_id="abc123", base_branch="main")
    assert ws.info().branch_name == "agent/task-abc123"

    # Path traversal and .git tampering must be blocked
    with pytest.raises(WorkspaceSecurityError):
        ws.resolve_path("../secret.txt")
    with pytest.raises(WorkspaceSecurityError):
        ws.resolve_path(".git/config")
    with pytest.raises(PolicyViolationError):
        ws.run_command("rm -rf /")
    with pytest.raises(WorkspaceSecurityError):
        ws.run_command("git checkout main")

    # Writes and commits happen only on agent/task-abc123; main stays untouched
    ws.write_text("app.py", "VALUE = 2\n")
    task_commit = ws.git_commit("update value")
    assert task_commit != main_head_before
    main_head_after = subprocess.check_output(
        ["git", "rev-parse", "main"], cwd=repo_dir, text=True
    ).strip()
    assert main_head_after == main_head_before


def test_deterministic_router_fallback_and_capability_unavailable(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    _create_git_repo(repo_dir)
    ws = LocalBranchWorkspace(repo_dir, task_id="router1", base_branch="main")

    policy = ToolPolicyEngine()
    registry = ToolRegistry(policy)
    registry.register_provider(FilesystemToolProvider(ws))
    registry.register_provider(GitToolProvider(ws))
    registry.register_provider(ShellBuildTestToolProvider(ws))

    router = RuntimeRouter(
        runtimes={
            "copilot": _StubRuntime("copilot", healthy=True, programmatic=False),  # IDE-only rejected
            "antigravity": _StubRuntime("antigravity", healthy=False, programmatic=True),
            "adk_native": _StubRuntime("adk_native", healthy=True, programmatic=True),
        },
        tool_registry=registry,
        policy_engine=policy,
    )
    dev_cfg = ProfileConfig(
        profile=AgentProfileName.DEVELOPER,
        required_capabilities=[Capability.CODE_READ, Capability.CODE_WRITE, Capability.UNIT_TEST],
        ordered_candidates=["antigravity", "copilot", "adk_native"],
    )
    decision = router.select_runtime(dev_cfg)
    assert decision.selected_runtime_id == "adk_native"
    assert decision.fallback_used is True
    assert "non_programmatic_surface" in decision.rejected_candidates["copilot"]
    assert "unhealthy" in decision.rejected_candidates["antigravity"]
    assert "injected_provider:filesystem_workspace" in decision.capability_report.provenance[Capability.CODE_WRITE]

    # Profile requiring browser with no browser provider -> CAPABILITY_UNAVAILABLE
    verifier_cfg = ProfileConfig(
        profile=AgentProfileName.PRODUCTION_VERIFIER,
        required_capabilities=[Capability.BROWSER],
        ordered_candidates=["adk_native"],
    )
    with pytest.raises(CapabilityUnavailableError):
        router.select_runtime(verifier_cfg)
