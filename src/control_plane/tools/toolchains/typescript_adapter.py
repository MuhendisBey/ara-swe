"""TypeScript & Tizen Web ToolchainAdapter using safe run_argv execution with optional Docker Node 20 isolation (ADR-019)."""

from __future__ import annotations

import json
import os
import shutil
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from control_plane.tools.toolchains.base import ToolchainExecutionOutcome
from control_plane.tools.workspace import ExecutionWorkspace

_ESLINT_CONFIG_FILES = (
    "eslint.config.js",
    "eslint.config.mjs",
    "eslint.config.cjs",
    "eslint.config.ts",
    ".eslintrc",
    ".eslintrc.js",
    ".eslintrc.cjs",
    ".eslintrc.json",
    ".eslintrc.yml",
    ".eslintrc.yaml",
)

_NON_INTERACTIVE_ENV = {"CI": "true"}


class TypeScriptToolchainAdapter:
    """Safe subprocess-argv TypeScript + Tizen Web ToolchainAdapter (shell=False, CI=true, optional Docker Node 20)."""

    def __init__(
        self,
        *,
        docker_mode: bool | None = None,
        node_image: str | None = None,
    ) -> None:
        self._docker_mode = (
            docker_mode
            if docker_mode is not None
            else os.getenv("CONTROL_PLANE_DOCKER_TOOLCHAIN", "").strip().lower()
            in {"1", "true", "yes"}
        )
        self._node_image = node_image or os.getenv(
            "CONTROL_PLANE_NODE_IMAGE", "node:20-bookworm-slim"
        )

    @property
    def toolchain_id(self) -> str:
        return "typescript"

    def _docker_active(self) -> bool:
        return self._docker_mode and shutil.which("docker") is not None

    def _wrap_argv(self, ws_root: Path, argv: list[str]) -> list[str]:
        if not self._docker_active():
            return argv
        container_argv = list(argv)
        root_prefix = f"{ws_root}/"
        if container_argv and container_argv[0].startswith(root_prefix):
            container_argv[0] = "./" + container_argv[0][len(root_prefix) :]
        docker_cmd = [
            "docker",
            "run",
            "--rm",
            "--init",
            "-e",
            "CI=true",
            "-e",
            "HOME=/tmp",
            "-v",
            f"{ws_root}:/workspace",
            "-w",
            "/workspace",
        ]
        if hasattr(os, "getuid") and hasattr(os, "getgid"):
            docker_cmd.extend(["-u", f"{os.getuid()}:{os.getgid()}"])
        docker_cmd.append(self._node_image)
        docker_cmd.extend(container_argv)
        return docker_cmd

    def _has_node_tool(self, tool: str) -> bool:
        if self._docker_active() and tool in {"node", "npm", "npx"}:
            return True
        return shutil.which(tool) is not None

    def detect(self, workspace: ExecutionWorkspace) -> bool:
        ws_root = Path(workspace.info().workspace_root).resolve()
        if any(
            (ws_root / name).is_file()
            for name in ("tsconfig.json", "package.json", "config.xml")
        ):
            return True
        return any(f.endswith((".ts", ".tsx")) for f in workspace.list_files("."))

    @staticmethod
    def _read_package_json(ws_root: Path) -> dict[str, Any]:
        pkg_file = ws_root / "package.json"
        if not pkg_file.is_file():
            return {}
        try:
            data = json.loads(pkg_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _local_bin(ws_root: Path, binary_name: str) -> str | None:
        candidate = ws_root / "node_modules" / ".bin" / binary_name
        if candidate.is_file():
            return str(candidate)
        return None

    @staticmethod
    def _has_eslint_config(ws_root: Path, pkg: dict[str, Any]) -> bool:
        if "eslintConfig" in pkg:
            return True
        return any((ws_root / cfg).is_file() for cfg in _ESLINT_CONFIG_FILES)

    def install_dependencies(
        self, workspace: ExecutionWorkspace
    ) -> ToolchainExecutionOutcome:
        ws_root = Path(workspace.info().workspace_root).resolve()
        pkg_file = ws_root / "package.json"
        if not pkg_file.is_file():
            return ToolchainExecutionOutcome(
                passed=True,
                exit_code=0,
                duration_ms=0,
                summary="Skipped dependency install (no package.json found).",
                raw_output="No package.json present; skipped.\n",
                artifact_name="ts_install_dependencies.log",
                structured={"toolchain": self.toolchain_id, "passed": True, "skipped": True},
            )
        if (ws_root / "node_modules").is_dir():
            return ToolchainExecutionOutcome(
                passed=True,
                exit_code=0,
                duration_ms=0,
                summary="Skipped dependency install (node_modules already present).",
                raw_output="node_modules directory exists; skipped npm install.\n",
                artifact_name="ts_install_dependencies.log",
                structured={
                    "toolchain": self.toolchain_id,
                    "passed": True,
                    "skipped": True,
                    "reason": "node_modules_present",
                },
            )
        if not self._has_node_tool("npm"):
            return ToolchainExecutionOutcome(
                passed=False,
                exit_code=127,
                duration_ms=0,
                summary="npm executable not found on PATH.",
                raw_output="npm executable not found on PATH.\n",
                artifact_name="ts_install_dependencies.log",
                structured={"toolchain": self.toolchain_id, "passed": False},
            )
        argv = (
            ["npm", "ci", "--no-audit", "--no-fund"]
            if (ws_root / "package-lock.json").is_file()
            else ["npm", "install", "--no-audit", "--no-fund"]
        )
        res = workspace.run_argv(
            self._wrap_argv(ws_root, argv),
            timeout_seconds=300,
            env_overrides=_NON_INTERACTIVE_ENV,
        )
        raw_out = f"$ {res.command}\nEXIT={res.exit_code}\n{res.stdout}\n{res.stderr}\n"
        passed = res.exit_code == 0
        return ToolchainExecutionOutcome(
            passed=passed,
            exit_code=res.exit_code,
            duration_ms=res.duration_ms,
            summary=f"{argv[0]} {argv[1]} exit={res.exit_code}",
            raw_output=raw_out,
            artifact_name="ts_install_dependencies.log",
            structured={
                "toolchain": self.toolchain_id,
                "docker_mode": self._docker_active(),
                "passed": passed,
                "command": res.command,
                "stdout": res.stdout[:4000],
                "stderr": res.stderr[:4000],
            },
        )

    def _select_build_argv(self, ws_root: Path, pkg: dict[str, Any]) -> list[str] | None:
        has_tsconfig = (ws_root / "tsconfig.json").is_file()
        scripts = pkg.get("scripts", {}) if isinstance(pkg.get("scripts"), dict) else {}
        local_tsc = self._local_bin(ws_root, "tsc")
        # When package.json defines an explicit 'build' script alongside Vite/Tizen bundling in Docker/CI, prefer it if it already checks TS or when no local tsc is used directly
        if "build" in scripts and self._docker_active() and self._has_node_tool("npm"):
            return ["npm", "run", "build"]
        if has_tsconfig and local_tsc is not None:
            return [local_tsc, "--noEmit"]
        if has_tsconfig and shutil.which("tsc") is not None:
            return ["tsc", "--noEmit"]
        if "typecheck" in scripts and self._has_node_tool("npm"):
            return ["npm", "run", "typecheck"]
        if "build" in scripts and self._has_node_tool("npm"):
            return ["npm", "run", "build"]
        if has_tsconfig and self._has_node_tool("npx"):
            return ["npx", "--no-install", "tsc", "--noEmit"]
        return None

    def build(self, workspace: ExecutionWorkspace) -> ToolchainExecutionOutcome:
        start = time.monotonic()
        ws_root = Path(workspace.info().workspace_root).resolve()
        pkg = self._read_package_json(ws_root)
        build_argv = self._select_build_argv(ws_root, pkg)

        logs: list[str] = []
        structured: dict[str, Any] = {
            "toolchain": self.toolchain_id,
            "docker_mode": self._docker_active(),
        }
        exit_code = 0
        passed = True

        if build_argv is not None:
            res = workspace.run_argv(
                self._wrap_argv(ws_root, build_argv),
                timeout_seconds=180,
                env_overrides=_NON_INTERACTIVE_ENV,
            )
            logs.append(f"$ {res.command}\nEXIT={res.exit_code}\n{res.stdout}\n{res.stderr}".strip())
            structured.update(
                {
                    "command": res.command,
                    "stdout": res.stdout[:4000],
                    "stderr": res.stderr[:4000],
                }
            )
            if res.exit_code != 0:
                passed = False
                exit_code = res.exit_code
        elif not (ws_root / "config.xml").is_file():
            duration_ms = int((time.monotonic() - start) * 1000)
            msg = "No TypeScript build runner configured (missing tsconfig.json/tsc or package.json build/typecheck script)."
            return ToolchainExecutionOutcome(
                passed=False,
                exit_code=1,
                duration_ms=duration_ms,
                summary=msg,
                raw_output=msg + "\n",
                artifact_name="typescript_build.log",
                structured={"toolchain": self.toolchain_id, "passed": False},
            )

        # Validate Tizen config.xml and optionally run `tizen build-web`
        config_xml = ws_root / "config.xml"
        if config_xml.is_file():
            try:
                root_el = ET.fromstring(config_xml.read_text(encoding="utf-8"))
                structured["tizen_manifest_present"] = True
                structured["tizen_manifest_valid"] = True
                structured["tizen_widget_id"] = root_el.attrib.get("id", "")
                if shutil.which("tizen") is not None:
                    structured["tizen_cli_available"] = True
                    tizen_res = workspace.run_argv(
                        ["tizen", "build-web", "--", "."],
                        env_overrides=_NON_INTERACTIVE_ENV,
                    )
                    logs.append(
                        f"$ {tizen_res.command}\nEXIT={tizen_res.exit_code}\n{tizen_res.stdout}\n{tizen_res.stderr}".strip()
                    )
                    if tizen_res.exit_code != 0:
                        passed = False
                        exit_code = tizen_res.exit_code
                else:
                    structured["tizen_cli_available"] = False
                    logs.append(
                        "Tizen config.xml validated cleanly; tizen CLI not on PATH (skipped tizen build-web)."
                    )
            except ET.ParseError as exc:
                passed = False
                exit_code = 1
                err_msg = f"Invalid Tizen config.xml: {exc}"
                structured["tizen_manifest_present"] = True
                structured["tizen_manifest_valid"] = False
                structured["tizen_error"] = err_msg
                logs.append(err_msg)
        else:
            structured["tizen_manifest_present"] = False

        structured["passed"] = passed
        duration_ms = int((time.monotonic() - start) * 1000)
        return ToolchainExecutionOutcome(
            passed=passed,
            exit_code=exit_code,
            duration_ms=duration_ms,
            summary=f"typescript build exit={exit_code}",
            raw_output="\n\n".join(logs) + "\n",
            artifact_name="typescript_build.log",
            structured=structured,
        )

    def unit_test(
        self, workspace: ExecutionWorkspace, target: str = "tests"
    ) -> ToolchainExecutionOutcome:
        resolved = workspace.resolve_path(target)
        ws_root = Path(workspace.info().workspace_root).resolve()
        rel_target = resolved.relative_to(ws_root).as_posix()
        pkg = self._read_package_json(ws_root)
        scripts = pkg.get("scripts", {}) if isinstance(pkg.get("scripts"), dict) else {}

        pass_filter = target not in {"", "."} and resolved.exists()
        local_vitest = self._local_bin(ws_root, "vitest")
        local_jest = self._local_bin(ws_root, "jest")

        argv: list[str] | None = None
        if local_vitest is not None:
            argv = [local_vitest, "run"]
            if pass_filter:
                argv.append(rel_target)
        elif local_jest is not None:
            argv = [local_jest, "--ci"]
            if pass_filter:
                argv.append(rel_target)
        elif "test" in scripts and self._has_node_tool("npm"):
            argv = ["npm", "test"]
            if pass_filter:
                argv.extend(["--", rel_target])

        if argv is None:
            msg = "No TypeScript unit test runner configured (missing vitest/jest or package.json test script)."
            return ToolchainExecutionOutcome(
                passed=False,
                exit_code=1,
                duration_ms=0,
                summary=msg,
                raw_output=msg + "\n",
                artifact_name="typescript_unit_tests.log",
                structured={"toolchain": self.toolchain_id, "passed": False},
            )

        res = workspace.run_argv(
            self._wrap_argv(ws_root, argv),
            timeout_seconds=180,
            env_overrides=_NON_INTERACTIVE_ENV,
        )
        raw_out = f"$ {res.command}\nEXIT={res.exit_code}\n{res.stdout}\n{res.stderr}\n"
        passed = res.exit_code == 0
        return ToolchainExecutionOutcome(
            passed=passed,
            exit_code=res.exit_code,
            duration_ms=res.duration_ms,
            summary=f"typescript unit tests exit={res.exit_code}",
            raw_output=raw_out,
            artifact_name="typescript_unit_tests.log",
            structured={
                "toolchain": self.toolchain_id,
                "docker_mode": self._docker_active(),
                "passed": passed,
                "command": res.command,
                "stdout": res.stdout[:4000],
                "stderr": res.stderr[:4000],
            },
        )

    def static_analysis(self, workspace: ExecutionWorkspace) -> ToolchainExecutionOutcome:
        ws_root = Path(workspace.info().workspace_root).resolve()
        pkg = self._read_package_json(ws_root)
        scripts = pkg.get("scripts", {}) if isinstance(pkg.get("scripts"), dict) else {}
        has_eslint = self._has_eslint_config(ws_root, pkg)
        local_eslint = self._local_bin(ws_root, "eslint")

        argv: list[str] | None = None
        if has_eslint and local_eslint is not None:
            argv = [local_eslint, "."]
        elif has_eslint and shutil.which("eslint") is not None:
            argv = ["eslint", "."]
        elif "lint" in scripts and self._has_node_tool("npm"):
            argv = ["npm", "run", "lint"]

        if argv is not None:
            res = workspace.run_argv(
                self._wrap_argv(ws_root, argv),
                timeout_seconds=180,
                env_overrides=_NON_INTERACTIVE_ENV,
            )
            raw_out = f"$ {res.command}\nEXIT={res.exit_code}\n{res.stdout}\n{res.stderr}\n"
            passed = res.exit_code == 0
            return ToolchainExecutionOutcome(
                passed=passed,
                exit_code=res.exit_code,
                duration_ms=res.duration_ms,
                summary=f"typescript static analysis exit={res.exit_code}",
                raw_output=raw_out,
                artifact_name="typescript_static_analysis.log",
                structured={
                    "toolchain": self.toolchain_id,
                    "docker_mode": self._docker_active(),
                    "passed": passed,
                    "command": res.command,
                    "stdout": res.stdout[:4000],
                    "stderr": res.stderr[:4000],
                },
            )

        # Fallback to tsc --noEmit / build check when ESLint is not configured
        fallback = self.build(workspace)
        structured = dict(fallback.structured)
        structured["fallback"] = "tsc_no_emit"
        return ToolchainExecutionOutcome(
            passed=fallback.passed,
            exit_code=fallback.exit_code,
            duration_ms=fallback.duration_ms,
            summary=f"typescript static analysis (tsc fallback) exit={fallback.exit_code}",
            raw_output=fallback.raw_output,
            artifact_name="typescript_static_analysis.log",
            structured=structured,
        )
