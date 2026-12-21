"""Unit tests for ADR-020: McpToolProvider, DeclarativeDeployProvider, and SkillSpec / PARAMETER binding."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from control_plane.config import CONFIG_DIR
from control_plane.domain import (
    AbstractContract,
    AgentProfileName,
    BindingSlotKind,
    BindingValidationError,
    Capability,
    ConcreteBinding,
    DeploymentResultStatus,
    LocalBindingManifest,
    PolicyViolationError,
    RequiredBindingSlot,
)
from control_plane.memory.contracts import AutomationLevel
from control_plane.memory.skill_registry import SkillRegistry
from control_plane.runtimes.adk_native import ADKNativeRuntime
from control_plane.tools.contracts import ToolExecutionContext
from control_plane.tools.policy import ToolPolicyEngine
from control_plane.tools.providers.declarative_deploy import DeclarativeDeployProvider
from control_plane.tools.providers.mcp_bridge import (
    InMemoryMcpTransport,
    McpServerConfig,
    McpToolOverride,
    McpToolProvider,
    build_configured_mcp_providers,
    load_mcp_server_configs,
)
from control_plane.tools.registry import ToolRegistry
from control_plane.tools.workspace import LocalBranchWorkspace


def test_mcp_tool_provider_policy_ceiling_idempotency_and_adk_dynamic_binding() -> None:
    transport = InMemoryMcpTransport(healthy=True)
    transport.register_tool(
        "inspect_containers",
        description="Inspect container statuses over MCP",
        handler=lambda args: {"containers": ["hyperhdr", "control-service"], "env": args.get("env", "staging")},
    )
    transport.register_tool(
        "restart_stack",
        description="Restart remote stack over MCP",
        handler=lambda args: {"restarted": True, "service": args.get("service", "all")},
    )

    cfg = McpServerConfig(
        server_id="proxmox_docker",
        enabled=True,
        transport="in_memory",
        default_capability=Capability.OBSERVABILITY,
        default_mutating=False,
        tool_prefix="mcp_",
        tool_overrides={
            "restart_stack": McpToolOverride(
                canonical_name="mcp_restart_stack",
                capability=Capability.DEPLOYMENT,
                mutating=True,
            )
        },
    )
    provider = McpToolProvider(cfg, transport=transport)

    # YAML Hard Ceiling denies Capability.DEPLOYMENT -> mcp_restart_stack is stripped!
    policy = ToolPolicyEngine({"hard_ceiling": {"denied_capabilities": ["deployment"], "denied_tools": []}})
    reg_denied = ToolRegistry(policy)
    reg_denied.register_provider(provider)
    resolved_denied = reg_denied.resolve_tools(AgentProfileName.DEPLOYMENT)
    assert "mcp_inspect_containers" in resolved_denied
    assert "mcp_restart_stack" not in resolved_denied

    # Without denial, mutating MCP call requires idempotency_key
    open_reg = ToolRegistry(ToolPolicyEngine())
    open_reg.register_provider(provider)
    no_idem_ctx = ToolExecutionContext(
        task_id="t-mcp-1",
        correlation_id="corr-1",
        actor_profile=AgentProfileName.DEPLOYMENT,
        idempotency_key=None,
    )
    with pytest.raises(PolicyViolationError):
        open_reg.execute("mcp_restart_stack", {"service": "control-service"}, no_idem_ctx)

    ok_ctx = no_idem_ctx.model_copy(update={"idempotency_key": "t-mcp-1:call:1"})
    res = open_reg.execute("mcp_restart_stack", {"service": "control-service"}, ok_ctx)
    assert res.status == "ok"
    assert res.structured["mcp_server"] == "proxmox_docker"
    assert res.structured["restarted"] is True

    # Dynamic FunctionTool binding in ADKNativeRuntime includes MCP tools
    adk_rt = ADKNativeRuntime(open_reg)
    fn_tools = adk_rt._build_adk_tools(AgentProfileName.DEPLOYMENT, lambda name, payload: {})
    tool_names = {ft.func.__name__ for ft in fn_tools}
    assert {"mcp_inspect_containers", "mcp_restart_stack"} <= tool_names


def test_default_mcp_servers_yaml_loads_and_disabled_by_default() -> None:
    configs = load_mcp_server_configs(CONFIG_DIR / "mcp_servers.yaml")
    assert len(configs) >= 3
    assert all(cfg.enabled is False for cfg in configs)
    assert build_configured_mcp_providers(CONFIG_DIR / "mcp_servers.yaml") == []


def test_declarative_deploy_provider_argv_binding_policy_and_unknown_recovery(tmp_path: Path) -> None:
    repo = tmp_path / "tizen-tv-app"
    ws = LocalBranchWorkspace(repo, task_id="dep01", bootstrap_if_empty=True)
    ws.write_text(
        "deploy/targets.yaml",
        """
version: "1.0"
targets:
  tv_staging:
    description: "Samsung Tizen TV staging target (node stub)"
    required_bindings:
      - TV_IP
      - TIZEN_APP_ID
    ambiguous_exit_codes: [124, 255]
    deploy:
      commands:
        - ["node", "-e", "const fs=require('fs'); console.log('install ${TIZEN_APP_ID} v${ARTIFACT_VERSION} to ${TV_IP}'); fs.writeFileSync('.deployed_version', '${ARTIFACT_VERSION}');"]
    verify_version:
      argv: ["node", "-e", "const fs=require('fs'); console.log('active_version=' + (fs.existsSync('.deployed_version') ? fs.readFileSync('.deployed_version', 'utf8') : 'none'));"]
      version_regex: "active_version=([A-Za-z0-9._-]+)"
    rollback:
      argv: ["node", "-e", "const fs=require('fs'); fs.writeFileSync('.deployed_version', '${TARGET_VERSION}'); console.log('rolled_back=${TARGET_VERSION}');"]
  tv_ambiguous:
    required_bindings: ["TV_IP"]
    ambiguous_exit_codes: [255]
    deploy:
      argv: ["node", "-e", "console.error('sdb connection reset on ${TV_IP}'); process.exit(255);"]
    verify_version:
      argv: ["node", "-e", "console.log('0.9.9')"]
    rollback:
      argv: ["node", "-e", "console.log('rb')"]
  unsafe_cmd:
    required_bindings: ["TV_IP"]
    deploy:
      argv: ["rm", "-rf", "/tmp/${TV_IP}"]
    verify_version:
      argv: ["node", "-e", "console.log('1.0')"]
    rollback:
      argv: ["node", "-e", "console.log('rb')"]
  sudo_cmd:
    required_bindings: ["TV_IP"]
    deploy:
      argv: ["sudo", "echo", "${TV_IP}"]
    verify_version:
      argv: ["node", "-e", "console.log('1.0')"]
    rollback:
      argv: ["node", "-e", "console.log('rb')"]
""".lstrip(),
    )

    ctx = ToolExecutionContext(
        task_id="dep01",
        correlation_id="corr-dep",
        actor_profile=AgentProfileName.DEPLOYMENT,
        idempotency_key="dep01:1",
    )

    # Missing TV_IP binding blocks execution BEFORE running any subprocess
    unbound_provider = DeclarativeDeployProvider(ws, binding_manifest={"TIZEN_APP_ID": "TizenApp.Main"})
    with pytest.raises(BindingValidationError, match="TV_IP"):
        unbound_provider.execute("deploy_release", {"version": "1.2.3", "environment": "tv_staging"}, ctx)

    # Bound with RFC 5737 IP and validated manifest -> executes deploy, verify_version, and rollback via argv (shell=False)
    manifest = LocalBindingManifest(
        manifest_id="bind-tv-staging",
        bindings={
            "TV_IP": ConcreteBinding(
                slot_name="TV_IP",
                kind=BindingSlotKind.PARAMETER,
                parameter_value="192.0.2.20",
            ),
            "TIZEN_APP_ID": ConcreteBinding(
                slot_name="TIZEN_APP_ID",
                kind=BindingSlotKind.PARAMETER,
                parameter_value="TizenApp.Main",
            ),
        },
        is_valid=True,
    )
    bound_provider = DeclarativeDeployProvider(ws, binding_manifest=manifest)
    assert bound_provider.health().healthy is True

    dep_res = bound_provider.execute("deploy_release", {"version": "1.2.3", "environment": "tv_staging"}, ctx)
    assert dep_res.status == "ok"
    assert dep_res.structured["result"] == DeploymentResultStatus.SUCCEEDED.value
    assert dep_res.structured["active_version"] == "1.2.3"

    ver_res = bound_provider.execute("verify_target_version", {"environment": "tv_staging"}, ctx)
    assert ver_res.status == "ok"
    assert ver_res.structured["active_version"] == "1.2.3"

    rb_res = bound_provider.execute(
        "rollback_release", {"target_version": "1.2.2", "environment": "tv_staging"}, ctx
    )
    assert rb_res.status == "ok"
    assert rb_res.structured["result"] == DeploymentResultStatus.ROLLED_BACK.value

    ver_after_rb = bound_provider.execute("verify_target_version", {"environment": "tv_staging"}, ctx)
    assert ver_after_rb.structured["active_version"] == "1.2.2"

    # Ambiguous exit code (255) -> DeploymentResultStatus.UNKNOWN (triggers S9 target verification)
    amb_res = bound_provider.execute("deploy_release", {"version": "1.2.4", "environment": "tv_ambiguous"}, ctx)
    assert amb_res.status == "error"
    assert amb_res.retryable is True
    assert amb_res.structured["result"] == DeploymentResultStatus.UNKNOWN.value

    # Policy-forbidden command (sudo) blocked by LocalBranchWorkspace.validate_command
    with pytest.raises(PolicyViolationError):
        bound_provider.execute("deploy_release", {"version": "1.2.5", "environment": "sudo_cmd"}, ctx)


def test_skill_specs_yaml_load_and_parameter_contract() -> None:
    specs = SkillRegistry.load_skills_dir(CONFIG_DIR / "skills")
    by_id = {s.skill_id: s for s in specs}
    assert {"tizen-wgt-deploy", "proxmox-docker-deploy"} <= set(by_id.keys())
    tizen = by_id["tizen-wgt-deploy"]
    assert tizen.automation_level == AutomationLevel.SKILL_PROCEDURE
    slot_names = {slot.slot_name for slot in tizen.required_bindings}
    assert {"deploy_capability", "TV_IP", "TIZEN_APP_ID"} <= slot_names

    # Ensure PARAMETER contract validates cleanly
    contract = AbstractContract(
        statement=tizen.statement,
        ordered_steps=tizen.ordered_steps,
        verification_checks=tizen.verification_checks,
        required_bindings=[
            RequiredBindingSlot(
                slot_name="TV_IP",
                kind=BindingSlotKind.PARAMETER,
                validation_pattern=r"^[A-Za-z0-9._-]+$",
            )
        ],
    )
    assert json.loads(contract.model_dump_json())["required_bindings"][0]["kind"] == "PARAMETER"
