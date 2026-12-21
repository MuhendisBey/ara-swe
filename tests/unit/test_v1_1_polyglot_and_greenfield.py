"""Unit tests for V1.1: Greenfield Bootstrap, Polyglot Toolchains, and TypeScript/Tizen TopologyExtractor (ADR-019)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from control_plane.domain import (
    AgentProfileName,
    Capability,
    ControlPlaneError,
    NodeLabel,
    RelationshipType,
    RepositoryRef,
    WorkspaceSecurityError,
)
from control_plane.memory.extractors import (
    TypeScriptTopologyExtractor,
    build_default_extractor_registry,
)
from control_plane.tools.contracts import ToolExecutionContext
from control_plane.tools.providers.shell_build_test import ShellBuildTestToolProvider
from control_plane.tools.toolchains import (
    PythonToolchainAdapter,
    ToolchainRegistry,
    TypeScriptToolchainAdapter,
    build_default_toolchain_registry,
)
from control_plane.tools.workspace import LocalBranchWorkspace


def _write_node_bin(bin_dir: Path, name: str, script_body: str) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    target = bin_dir / name
    target.write_text(f"#!/usr/bin/env node\n{script_body}\n", encoding="utf-8")
    target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def test_greenfield_bootstrap_from_nonexistent_dir_keeps_main_clean(tmp_path: Path) -> None:
    repo_dir = tmp_path / "tizen-tv-browser"
    assert not repo_dir.exists()

    ws = LocalBranchWorkspace(repo_dir, task_id="gf01", base_branch="main", bootstrap_if_empty=True)
    info = ws.info()
    assert info.branch_name == "agent/task-gf01"
    main_sha = subprocess.check_output(["git", "rev-parse", "main"], cwd=repo_dir, text=True).strip()
    assert main_sha == info.head_commit

    # Write files only on agent/task-gf01
    ws.write_text("package.json", json.dumps({"name": "tizen-tv-browser", "version": "0.1.0"}))
    ws.write_text("src/app.ts", "export function bootBrowser(): string { return 'ready'; }\n")
    task_commit = ws.git_commit("feat: initial browser scaffold")
    assert task_commit != main_sha

    diff = ws.git_diff()
    assert "src/app.ts" in diff
    assert "bootBrowser" in diff
    # main remains anchored on the empty bootstrap commit
    assert subprocess.check_output(["git", "rev-parse", "main"], cwd=repo_dir, text=True).strip() == main_sha
    assert subprocess.check_output(["git", "ls-tree", "-r", "--name-only", "main"], cwd=repo_dir, text=True).strip() == ""


def test_greenfield_unborn_head_leaves_untracked_files_off_main(tmp_path: Path) -> None:
    repo_dir = tmp_path / "unborn"
    repo_dir.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "README.md").write_text("# Uncommitted draft\n", encoding="utf-8")

    ws = LocalBranchWorkspace(repo_dir, task_id="gf02", base_branch="main", bootstrap_if_empty=True)
    assert ws.info().branch_name == "agent/task-gf02"
    main_tree = subprocess.check_output(["git", "ls-tree", "-r", "--name-only", "main"], cwd=repo_dir, text=True).strip()
    assert main_tree == ""
    assert "README.md" in ws.list_files(".")


def test_greenfield_bootstrap_disabled_and_umbrella_guard(tmp_path: Path) -> None:
    empty_dir = tmp_path / "not-a-repo"
    empty_dir.mkdir()
    with pytest.raises(WorkspaceSecurityError):
        LocalBranchWorkspace(empty_dir, task_id="gf03", bootstrap_if_empty=False)

    umbrella = tmp_path / "umbrella"
    child_repo = umbrella / "child-service"
    child_repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=child_repo, check=True, capture_output=True)

    with pytest.raises(WorkspaceSecurityError, match="umbrella"):
        LocalBranchWorkspace(umbrella, task_id="gf04", bootstrap_if_empty=True)


def test_repository_ref_backward_compatible_defaults() -> None:
    ref = RepositoryRef(repo_name="demo", repo_path="/tmp/demo")
    assert ref.bootstrap_if_empty is True
    assert ref.toolchain is None


def test_toolchain_registry_detection_and_explicit_override(tmp_path: Path) -> None:
    registry = build_default_toolchain_registry()

    ts_repo = tmp_path / "ts-app"
    ws_ts = LocalBranchWorkspace(ts_repo, task_id="tc-ts", bootstrap_if_empty=True)
    ws_ts.write_text("package.json", '{"name": "ts-app"}')
    ws_ts.write_text("tsconfig.json", '{"compilerOptions": {"strict": true}}')
    assert registry.resolve(ws_ts).toolchain_id == "typescript"
    assert registry.resolve(ws_ts, explicit_toolchain="tizen").toolchain_id == "typescript"

    py_repo = tmp_path / "py-app"
    ws_py = LocalBranchWorkspace(py_repo, task_id="tc-py", bootstrap_if_empty=True)
    ws_py.write_text("pyproject.toml", '[project]\nname = "py-app"\nversion = "0.1.0"\n')
    assert registry.resolve(ws_py).toolchain_id == "python"

    with pytest.raises(ControlPlaneError):
        registry.resolve(ws_py, explicit_toolchain="cobol")


def test_typescript_toolchain_adapter_real_node_execution_and_path_jail(tmp_path: Path) -> None:
    repo = tmp_path / "tizen-app"
    ws = LocalBranchWorkspace(repo, task_id="ts-exec", bootstrap_if_empty=True)
    ws.write_text(
        "package.json",
        json.dumps(
            {
                "name": "tizen-browser",
                "version": "0.1.0",
                "scripts": {"test": "node -e \"console.log('tests ok')\""},
            }
        ),
    )
    ws.write_text("tsconfig.json", '{"compilerOptions": {"target": "ES2020"}}')
    ws.write_text(
        "config.xml",
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<widget xmlns="http://www.w3.org/ns/widgets" id="http://example.invalid/TizenBrowser">\n'
        '  <content src="index.html"/>\n'
        "</widget>\n",
    )

    bin_dir = ws.root / "node_modules" / ".bin"
    _write_node_bin(
        bin_dir,
        "tsc",
        "console.log('tsc stub passed arg=' + process.argv.slice(2).join(' ') + ' CI=' + process.env.CI);",
    )
    _write_node_bin(
        bin_dir,
        "vitest",
        "console.log('vitest stub passed CI=' + process.env.CI + ' args=' + process.argv.slice(2).join(' '));",
    )

    provider = ShellBuildTestToolProvider(ws)
    ctx = ToolExecutionContext(
        task_id="ts-exec",
        correlation_id="corr-1",
        actor_profile=AgentProfileName.DEVELOPER,
        idempotency_key="ts-exec:1",
    )

    # node_modules exists -> install_dependencies skips cleanly
    install_res = provider.execute("install_dependencies", {}, ctx)
    assert install_res.status == "ok"
    assert install_res.structured["skipped"] is True

    # build invokes local tsc --noEmit and validates Tizen config.xml
    build_res = provider.execute("run_build", {}, ctx)
    assert build_res.status == "ok"
    assert build_res.structured["toolchain"] == "typescript"
    assert build_res.structured["tizen_manifest_valid"] is True
    assert "CI=true" in build_res.structured["stdout"]

    # static_analysis falls back to tsc --noEmit when eslint config is absent
    lint_fallback = provider.execute("run_static_analysis", {}, ctx)
    assert lint_fallback.status == "ok"
    assert lint_fallback.structured["fallback"] == "tsc_no_emit"

    # Now add eslint config + bin and verify eslint path executes
    ws.write_text("eslint.config.js", "export default [];\n")
    _write_node_bin(bin_dir, "eslint", "console.log('eslint clean');")
    lint_eslint = provider.execute("run_static_analysis", {}, ctx)
    assert lint_eslint.status == "ok"
    assert "eslint clean" in lint_eslint.structured["stdout"]

    # unit_test runs vitest in CI mode and still enforces path jail
    test_res = provider.execute("run_unit_tests", {"target": "tests"}, ctx)
    assert test_res.status == "ok"
    assert "CI=true" in test_res.structured["stdout"]

    with pytest.raises(WorkspaceSecurityError):
        provider.execute("run_unit_tests", {"target": "../escape.ts"}, ctx)

    # Malformed config.xml fails build cleanly
    ws.write_text("config.xml", "<widget><broken></widget>")
    bad_build = provider.execute("run_build", {}, ctx)
    assert bad_build.status == "error"
    assert bad_build.structured["tizen_manifest_valid"] is False


def test_typescript_install_dependencies_invokes_npm_ci_or_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "ts-install"
    ws = LocalBranchWorkspace(repo, task_id="ts-inst", bootstrap_if_empty=True)
    ws.write_text("package.json", '{"name": "demo"}')
    ws.write_text("package-lock.json", '{"name": "demo", "lockfileVersion": 3}')

    recorded: list[tuple[list[str], dict[str, str] | None]] = []
    orig_run_argv = ws.run_argv

    def _spy_run_argv(argv: list[str], *, timeout_seconds: int = 120, env_overrides: dict[str, str] | None = None):
        recorded.append((argv, env_overrides))
        return orig_run_argv(["node", "-e", "console.log('npm ok')"], timeout_seconds=timeout_seconds, env_overrides=env_overrides)

    monkeypatch.setattr(ws, "run_argv", _spy_run_argv)
    adapter = TypeScriptToolchainAdapter()
    outcome = adapter.install_dependencies(ws)
    assert outcome.passed is True
    assert recorded[0][0] == ["npm", "ci", "--no-audit", "--no-fund"]
    assert recorded[0][1] == {"CI": "true"}


def test_python_adapter_prefers_workspace_venv(tmp_path: Path) -> None:
    repo = tmp_path / "py-venv"
    ws = LocalBranchWorkspace(repo, task_id="py-venv", bootstrap_if_empty=True)
    venv_py = ws.root / ".venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True, exist_ok=True)
    venv_py.write_text("", encoding="utf-8")
    os.chmod(venv_py, 0o755)
    assert PythonToolchainAdapter._resolve_python_executable(ws.root) == str(venv_py)


def test_typescript_topology_extractor_aliases_tests_and_tizen_manifest(tmp_path: Path) -> None:
    repo = tmp_path / "tizen-tv-browser"
    repo.mkdir()
    (repo / "tsconfig.json").write_text(
        """
        {
          // JSONC comment allowed
          "compilerOptions": {
            "baseUrl": ".",
            "paths": {
              "@/*": ["src/*"]
            },
          },
        }
        """,
        encoding="utf-8",
    )
    (repo / "config.xml").write_text(
        '<widget id="http://example.invalid/tv"><content src="index.html"/></widget>',
        encoding="utf-8",
    )
    (repo / "index.html").write_text(
        '<!doctype html><html><body><script type="module" src="./src/app/main.ts"></script></body></html>',
        encoding="utf-8",
    )
    (repo / "src" / "network").mkdir(parents=True)
    (repo / "src" / "app").mkdir(parents=True)
    (repo / "src" / "network" / "fetcher.ts").write_text(
        """
        export interface PageResponse { url: string; status: number; }
        export async function fetchPage(url: string): Promise<PageResponse> {
          return { url, status: 200 };
        }
        """,
        encoding="utf-8",
    )
    (repo / "src" / "app" / "main.ts").write_text(
        """
        import { fetchPage } from "@/network/fetcher";
        export class BrowserShell {
          async open(url: string) { return fetchPage(url); }
        }
        """,
        encoding="utf-8",
    )
    (repo / "src" / "network" / "fetcher.test.ts").write_text(
        """
        import { fetchPage } from "./fetcher.js";
        test("fetchPage returns 200", async () => { await fetchPage("https://example.invalid"); });
        """,
        encoding="utf-8",
    )

    registry = build_default_extractor_registry()
    extracted = registry.extract_all(
        repo,
        repo_urn="urn:kfabric:acme:eng:core:repository:tv",
        repo_name="tizen-tv-browser",
        org="acme",
        domain="eng",
        team="core",
    )

    assert TypeScriptTopologyExtractor().detect(repo) is True
    assert set(extracted.components) == {"app", "network", "tizen_manifest"}

    iface_names = {n["name"] for n in extracted.nodes.values() if n["label"] == NodeLabel.INTERFACE.value}
    assert {"PageResponse", "fetchPage", "BrowserShell"} <= iface_names

    test_files = {n["file_path"] for n in extracted.nodes.values() if n["label"] == NodeLabel.TEST.value}
    assert "src/network/fetcher.test.ts" in test_files

    rel_triples = {
        (extracted.nodes[e["from_id"]]["name"], e["rel"], extracted.nodes[e["to_id"]]["name"])
        for e in extracted.edges
        if e["from_id"] in extracted.nodes and e["to_id"] in extracted.nodes
    }
    assert ("app.main", RelationshipType.DEPENDS_ON.value, "network.fetcher") in rel_triples
    assert ("app", RelationshipType.DEPENDS_ON.value, "network") in rel_triples
    assert ("tizen_manifest", RelationshipType.DEPENDS_ON.value, "app.main") in rel_triples
    assert ("network.fetcher", RelationshipType.TESTED_BY.value, "fetcher.test") in rel_triples
    assert ("network", RelationshipType.TESTED_BY.value, "fetcher.test") in rel_triples


def test_toolchain_registry_has_python_and_typescript() -> None:
    reg: ToolchainRegistry = build_default_toolchain_registry()
    assert reg.available_toolchains() == [
        "bash",
        "c",
        "cpp",
        "perl",
        "python",
        "rust",
        "typescript",
    ]
    assert Capability.BUILD in {Capability.BUILD}


def test_typescript_docker_wrap_argv_and_gemini4_profile_tiers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from control_plane.config import load_profile_config

    monkeypatch.setattr("control_plane.tools.toolchains.typescript_adapter.shutil.which", lambda name: "/usr/local/bin/docker" if name == "docker" else None)
    adapter = TypeScriptToolchainAdapter(docker_mode=True, node_image="node:20-bookworm-slim")
    ws_root = (tmp_path / "app").resolve()
    wrapped = adapter._wrap_argv(ws_root, [str(ws_root / "node_modules" / ".bin" / "vitest"), "run"])
    assert wrapped[0:4] == ["docker", "run", "--rm", "--init"]
    assert "node:20-bookworm-slim" in wrapped
    assert "./node_modules/.bin/vitest" in wrapped
    assert adapter._has_node_tool("npm") is True

    assert load_profile_config(AgentProfileName.REVIEWER).llm_model == "gemini-4-carbon"
    assert load_profile_config(AgentProfileName.DEVELOPER).llm_model == "gemini-4-hydrogen"
    assert load_profile_config(AgentProfileName.QA).llm_model == "gemini-3.8-flash"
    assert load_profile_config(AgentProfileName.REPOSITORY_EXPLORER).llm_model == "gemini-3.5-flash-lite"
