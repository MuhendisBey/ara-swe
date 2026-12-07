"""Unit tests for ADR-021: Prompt Binding Extractor, EpicPlan DAG validator, EpicPlanner & CLI."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest
from control_plane.agents.planner import EpicPlanner, ReadOnlyRepoWorkspace, validate_epic_plan
from control_plane.cli import build_parser, main
from control_plane.config import load_profile_config
from control_plane.domain import (
    AgentProfileName,
    Capability,
    EpicPlan,
    EpicPlanValidationError,
    ExtractedRule,
    PlannedSlice,
    RepositoryRef,
    WorkspaceSecurityError,
)
from control_plane.security import (
    extract_and_scrub_bindings,
    is_private_rfc1918_ipv4,
    load_local_binding_manifest,
)
from control_plane.tools.policy import ToolPolicyEngine
from control_plane.tools.providers.declarative_deploy import DeclarativeDeployProvider
from control_plane.tools.providers.filesystem import FilesystemToolProvider
from control_plane.tools.providers.git_tools import GitToolProvider
from control_plane.tools.providers.shell_build_test import ShellBuildTestToolProvider
from control_plane.tools.registry import ToolRegistry


def _dyn_ip(*octets: int) -> str:
    return ".".join(str(o) for o in octets)


def test_is_private_rfc1918_ipv4_distinguishes_doc_and_loopback() -> None:
    assert is_private_rfc1918_ipv4(_dyn_ip(192, 168, 12, 34)) is True
    assert is_private_rfc1918_ipv4(_dyn_ip(10, 4, 8, 22)) is True
    assert is_private_rfc1918_ipv4(_dyn_ip(172, 16, 5, 9)) is True
    assert is_private_rfc1918_ipv4(_dyn_ip(172, 31, 255, 1)) is True

    assert is_private_rfc1918_ipv4("127.0.0.1") is False
    assert is_private_rfc1918_ipv4("192.0.2.10") is False
    assert is_private_rfc1918_ipv4("198.51.100.20") is False
    assert is_private_rfc1918_ipv4("203.0.113.5") is False
    assert is_private_rfc1918_ipv4("not-an-ip") is False


def test_extract_and_scrub_bindings_writes_0600_and_resolves_declarative_deploy(tmp_path: Path) -> None:
    repo_dir = tmp_path / "demo-service"
    (repo_dir / "deploy").mkdir(parents=True)
    targets_yaml = repo_dir / "deploy" / "targets.yaml"
    targets_yaml.write_text(
        """
version: "1.0"
targets:
  staging:
    required_bindings: ["SERVER_HOST", "TV_IP", "SSH_USER", "PREVIEW_PORT"]
    healthcheck_url: "http://127.0.0.1:${PREVIEW_PORT}/healthz"
    deploy:
      argv: ["echo", "${SERVER_HOST}", "${TV_IP}", "${SSH_USER}"]
    verify_version:
      argv: ["echo", "0.1.0"]
    rollback:
      argv: ["echo", "rollback"]
""",
        encoding="utf-8",
    )

    priv_server = _dyn_ip(192, 168, 44, 15)
    priv_tv = _dyn_ip(10, 20, 30, 40)
    priv_unlabeled = _dyn_ip(172, 22, 9, 11)
    synth_token = "sk" + "_" + ("a" * 24)
    raw_prompt = (
        f"Deploy to Server IP: {priv_server}, TV IP: {priv_tv}, SSH user: opsadmin, "
        f"PREVIEW_PORT=8099, and fallback node {priv_unlabeled}. "
        f"Token={synth_token}. Also check example 192.0.2.10 and loopback 127.0.0.1. "
        f"Repeat server {priv_server}."
    )

    bindings_path = tmp_path / "secure" / "bindings.yaml"
    res = extract_and_scrub_bindings(
        raw_prompt,
        "demo-service",
        bindings_path=bindings_path,
        targets_yaml_path=targets_yaml,
    )

    assert bindings_path.is_file()
    mode = stat.S_IMODE(bindings_path.stat().st_mode)
    assert mode == 0o600

    # Zero private IPs or tokens survive in scrubbed prompt
    for leaked in (priv_server, priv_tv, priv_unlabeled, synth_token):
        assert leaked not in res.scrubbed_prompt
    # RFC 5737 doc IP and loopback remain untouched
    assert "192.0.2.10" in res.scrubbed_prompt
    assert "127.0.0.1" in res.scrubbed_prompt

    assert "${SERVER_HOST}" in res.scrubbed_prompt
    assert "${TV_IP}" in res.scrubbed_prompt
    assert "${SSH_USER}" in res.scrubbed_prompt
    assert "${PREVIEW_PORT}" in res.scrubbed_prompt
    assert res.missing_target_bindings == []

    manifest = load_local_binding_manifest(bindings_path, repo_name="demo-service")
    params = manifest.parameter_map()
    assert params["SERVER_HOST"] == priv_server
    assert params["TV_IP"] == priv_tv
    assert params["SSH_USER"] == "opsadmin"
    assert params["PREVIEW_PORT"] == "8099"
    assert params["PRIVATE_HOST_1"] == priv_unlabeled

    ro_ws = ReadOnlyRepoWorkspace(repo_dir)
    decl = DeclarativeDeployProvider(ro_ws, binding_manifest=manifest)
    assert decl.resolve_healthcheck_url("staging") == "http://127.0.0.1:8099/healthz"


def _make_slice(
    sid: str,
    *,
    deps: list[str] | None = None,
    files: list[str] | None = None,
    criteria: list[str] | None = None,
) -> PlannedSlice:
    return PlannedSlice(
        slice_id=sid,
        title=f"Slice {sid}",
        objective=f"Implement {sid}",
        acceptance_criteria=criteria if criteria is not None else ["Works cleanly", "Boundary unit test passes"],
        dependencies=deps or [],
        estimated_files=files if files is not None else [f"src/{sid}.py", f"tests/test_{sid}.py"],
    )


def test_validate_epic_plan_orders_dag_and_rejects_invalid_plans() -> None:
    # Out-of-order slices get topologically ordered
    s2 = _make_slice("s2", deps=["s1"])
    s1 = _make_slice("s1")
    s3 = _make_slice("s3", deps=["s2"])
    plan = EpicPlan(
        epic_id="epic-dag",
        repo_name="demo",
        extracted_rules=[ExtractedRule(rule_id="r1", summary="Rule 1", statement="Always validate")],
        slices=[s3, s2, s1],
    )
    ordered = validate_epic_plan(plan)
    assert [s.slice_id for s in ordered] == ["s1", "s2", "s3"]

    # Cycle detection
    cyc = EpicPlan(
        epic_id="epic-cyc",
        repo_name="demo",
        slices=[_make_slice("a", deps=["b"]), _make_slice("b", deps=["a"])],
    )
    with pytest.raises(EpicPlanValidationError, match="cycle"):
        validate_epic_plan(cyc)

    # Unknown dependency
    unk = EpicPlan(
        epic_id="epic-unk",
        repo_name="demo",
        slices=[_make_slice("a", deps=["missing"])],
    )
    with pytest.raises(EpicPlanValidationError, match="unknown dependency"):
        validate_epic_plan(unk)

    # Self-dependency
    self_dep = EpicPlan(
        epic_id="epic-self",
        repo_name="demo",
        slices=[_make_slice("a", deps=["a"])],
    )
    with pytest.raises(EpicPlanValidationError, match="depend on itself"):
        validate_epic_plan(self_dep)

    # Empty/whitespace acceptance_criteria
    bad_crit = EpicPlan(
        epic_id="epic-crit",
        repo_name="demo",
        slices=[_make_slice("a", criteria=["valid item", "   "])],
    )
    with pytest.raises(EpicPlanValidationError, match="acceptance_criteria"):
        validate_epic_plan(bad_crit)

    # Bloated slice (> 8 estimated_files)
    bloated = EpicPlan(
        epic_id="epic-bloat",
        repo_name="demo",
        slices=[_make_slice("a", files=[f"src/f{i}.py" for i in range(9)])],
    )
    with pytest.raises(EpicPlanValidationError, match="max_files_per_slice"):
        validate_epic_plan(bloated)

    # Overlapping files between parallel slices without dependency edge
    overlap = EpicPlan(
        epic_id="epic-overlap",
        repo_name="demo",
        slices=[
            _make_slice("a", files=["src/shared.py"]),
            _make_slice("b", files=["src/shared.py"]),
        ],
    )
    with pytest.raises(EpicPlanValidationError, match="overlap on estimated_files"):
        validate_epic_plan(overlap)


@pytest.mark.asyncio
async def test_epic_planner_read_only_isolation_and_greenfield_vs_followup(tmp_path: Path) -> None:
    # Verify planner profile config & read-only ToolRegistry permissions
    planner_cfg = load_profile_config(AgentProfileName.PLANNER)
    assert planner_cfg.required_capabilities == [Capability.CODE_READ]
    assert planner_cfg.reasoning_tier == "high"

    ro_ws = ReadOnlyRepoWorkspace(tmp_path)
    with pytest.raises(WorkspaceSecurityError):
        ro_ws.write_text("evil.txt", "blocked")
    with pytest.raises(WorkspaceSecurityError):
        ro_ws.run_command("echo blocked")

    registry = ToolRegistry(ToolPolicyEngine())
    registry.register_provider(FilesystemToolProvider(ro_ws))
    registry.register_provider(GitToolProvider(ro_ws))
    registry.register_provider(ShellBuildTestToolProvider(ro_ws))
    resolved_tools = set(registry.resolve_tools(AgentProfileName.PLANNER).keys())
    assert resolved_tools == {"code_read", "list_files"}

    # Greenfield repo -> multi-slice plan (3 slices)
    greenfield_dir = tmp_path / "greenfield-app"
    greenfield_dir.mkdir()
    planner = EpicPlanner(llm_mode="deterministic")
    green_ref = RepositoryRef(repo_name="greenfield-app", repo_path=str(greenfield_dir), toolchain="python")
    green_plan, green_res = await planner.plan(
        scrubbed_prompt="Build a greenfield CLI tool with unit tests",
        repo_ref=green_ref,
    )
    assert len(green_plan.slices) == 3
    assert len(green_plan.extracted_rules) >= 1
    assert green_res.model_used is not None

    # Existing repo -> 1-slice scoped follow-up plan
    existing_dir = tmp_path / "existing-app"
    (existing_dir / "src").mkdir(parents=True)
    (existing_dir / "src" / "main.py").write_text("print('hi')\n", encoding="utf-8")
    existing_ref = RepositoryRef(repo_name="existing-app", repo_path=str(existing_dir), toolchain="python")
    followup_plan, _ = await planner.plan(
        scrubbed_prompt="Add --version flag to existing CLI",
        repo_ref=existing_ref,
    )
    assert len(followup_plan.slices) == 1


def test_cli_help_and_missing_api_key_fail_fast(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    parser = build_parser()
    assert parser.parse_args(["run", "--repo-dir", str(tmp_path), "--prompt", "hi"]).command == "run"
    assert parser.parse_args(["deploy", "--repo-dir", str(tmp_path), "--env", "staging"]).command == "deploy"

    with pytest.raises(SystemExit) as exc_run:
        main(["run", "--help"])
    assert exc_run.value.code == 0

    with pytest.raises(SystemExit) as exc_dep:
        main(["deploy", "--help"])
    assert exc_dep.value.code == 0

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("CONTROL_PLANE_LLM_MODE", "gemini")
    rc = main(["run", "--repo-dir", str(tmp_path), "--prompt", "hi"])
    assert rc == 2
    assert "GEMINI_API_KEY" in capsys.readouterr().err
