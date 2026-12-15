"""Bash / Bats ToolchainAdapter with optional Docker container isolation (ADR-019)."""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import Any

from control_plane.tools.toolchains.base import ToolchainExecutionOutcome
from control_plane.tools.toolchains.docker_runner import (
    NON_INTERACTIVE_ENV,
    is_docker_active,
    resolve_docker_mode,
    wrap_docker_argv,
)
from control_plane.tools.workspace import CommandResult, ExecutionWorkspace

_DEFAULT_BASH_IMAGE = "debian:bookworm-slim"
_SHELL_SCRIPT_EXTS = (".sh", ".bash")
_ALL_BASH_EXTS = (".sh", ".bash", ".bats")


class BashToolchainAdapter:
    """Safe subprocess-argv Bash/Bats ToolchainAdapter (shell=False, optional Docker isolation)."""

    def __init__(
        self,
        docker_mode: bool | None = None,
        bash_image: str | None = None,
    ) -> None:
        self._docker_mode = docker_mode
        self._bash_image_override = bash_image

    @property
    def toolchain_id(self) -> str:
        return "bash"

    def _docker_active(self) -> bool:
        return is_docker_active(resolve_docker_mode(self._docker_mode))

    def _wrap_argv(self, ws_root: Path, argv: list[str]) -> list[str]:
        image = self._bash_image_override or os.getenv(
            "CONTROL_PLANE_BASH_IMAGE", _DEFAULT_BASH_IMAGE
        )
        return wrap_docker_argv(
            ws_root,
            argv,
            image=image,
            docker_active=self._docker_active(),
        )

    def _has_bash(self) -> bool:
        if self._docker_active():
            return True
        return shutil.which("bash") is not None

    def _has_tool(
        self, workspace: ExecutionWorkspace, ws_root: Path, tool: str
    ) -> bool:
        if not self._docker_active():
            return shutil.which(tool) is not None
        probe = workspace.run_argv(
            self._wrap_argv(ws_root, [tool, "--version"]),
            timeout_seconds=30,
            env_overrides=NON_INTERACTIVE_ENV,
        )
        return probe.exit_code == 0

    def detect(self, workspace: ExecutionWorkspace) -> bool:
        return any(f.endswith(_ALL_BASH_EXTS) for f in workspace.list_files("."))

    @staticmethod
    def _is_test_script(rel_posix: str) -> bool:
        if rel_posix.endswith(".bats"):
            return True
        if not rel_posix.endswith(_SHELL_SCRIPT_EXTS):
            return False
        p = Path(rel_posix)
        if any(part in {"tests", "test"} for part in p.parts[:-1]):
            return True
        stem = p.stem.lower()
        return (
            stem.startswith("test_")
            or stem.endswith("_test")
            or stem.endswith("_tests")
        )

    def install_dependencies(
        self, workspace: ExecutionWorkspace
    ) -> ToolchainExecutionOutcome:
        _ = workspace
        return ToolchainExecutionOutcome(
            passed=True,
            exit_code=0,
            duration_ms=0,
            summary="Skipped dependency install (Bash toolchain).",
            raw_output="No dependency installation required for Bash scripts.\n",
            artifact_name="bash_install_dependencies.log",
            structured={
                "toolchain": self.toolchain_id,
                "passed": True,
                "skipped": True,
            },
        )

    def build(self, workspace: ExecutionWorkspace) -> ToolchainExecutionOutcome:
        ws_root = Path(workspace.info().workspace_root).resolve()
        if not self._has_bash():
            msg = "bash executable not found on PATH."
            return ToolchainExecutionOutcome(
                passed=False,
                exit_code=127,
                duration_ms=0,
                summary=msg,
                raw_output=msg + "\n",
                artifact_name="bash_build.log",
                structured={"toolchain": self.toolchain_id, "passed": False},
            )

        all_files = workspace.list_files(".")
        scripts = [f for f in all_files if f.endswith(_SHELL_SCRIPT_EXTS)]
        if not scripts:
            if any(f.endswith(".bats") for f in all_files):
                return ToolchainExecutionOutcome(
                    passed=True,
                    exit_code=0,
                    duration_ms=0,
                    summary="bash build ok (only .bats test files present).",
                    raw_output="Only .bats files found; skipped bash -n syntax check.\n",
                    artifact_name="bash_build.log",
                    structured={
                        "toolchain": self.toolchain_id,
                        "docker_mode": self._docker_active(),
                        "passed": True,
                        "files_checked": 0,
                    },
                )
            msg = "No Bash scripts (.sh/.bash) found in workspace."
            return ToolchainExecutionOutcome(
                passed=False,
                exit_code=1,
                duration_ms=0,
                summary=msg,
                raw_output=msg + "\n",
                artifact_name="bash_build.log",
                structured={"toolchain": self.toolchain_id, "passed": False},
            )

        argv = ["bash", "-n", *scripts]
        res = workspace.run_argv(
            self._wrap_argv(ws_root, argv),
            timeout_seconds=120,
            env_overrides=NON_INTERACTIVE_ENV,
        )
        raw_out = f"$ {res.command}\nEXIT={res.exit_code}\n{res.stdout}\n{res.stderr}\n"
        passed = res.exit_code == 0
        return ToolchainExecutionOutcome(
            passed=passed,
            exit_code=res.exit_code,
            duration_ms=res.duration_ms,
            summary=f"bash syntax build ({len(scripts)} scripts) exit={res.exit_code}",
            raw_output=raw_out,
            artifact_name="bash_build.log",
            structured={
                "toolchain": self.toolchain_id,
                "docker_mode": self._docker_active(),
                "passed": passed,
                "files_checked": len(scripts),
                "command": res.command,
                "stdout": res.stdout[:4000],
                "stderr": res.stderr[:4000],
            },
        )

    def unit_test(
        self, workspace: ExecutionWorkspace, target: str = "tests"
    ) -> ToolchainExecutionOutcome:
        resolved = workspace.resolve_path(target)
        start = time.monotonic()
        ws_root = Path(workspace.info().workspace_root).resolve()

        if resolved.is_file():
            rel_file = resolved.relative_to(ws_root).as_posix()
            bats_files = [rel_file] if rel_file.endswith(".bats") else []
            sh_tests = [rel_file] if rel_file.endswith(_SHELL_SCRIPT_EXTS) else []
        elif resolved.is_dir():
            rel_dir = resolved.relative_to(ws_root).as_posix()
            scoped = workspace.list_files(rel_dir)
            bats_files = [f for f in scoped if f.endswith(".bats")]
            if rel_dir == ".":
                sh_tests = [
                    f
                    for f in scoped
                    if f.endswith(_SHELL_SCRIPT_EXTS) and self._is_test_script(f)
                ]
            else:
                sh_tests = [f for f in scoped if f.endswith(_SHELL_SCRIPT_EXTS)]
        else:
            all_files = workspace.list_files(".")
            bats_files = [f for f in all_files if f.endswith(".bats")]
            sh_tests = [
                f
                for f in all_files
                if f.endswith(_SHELL_SCRIPT_EXTS) and self._is_test_script(f)
            ]

        if bats_files and self._has_tool(workspace, ws_root, "bats"):
            argv = ["bats", *bats_files]
            res = workspace.run_argv(
                self._wrap_argv(ws_root, argv),
                timeout_seconds=180,
                env_overrides=NON_INTERACTIVE_ENV,
            )
            raw_out = (
                f"$ {res.command}\nEXIT={res.exit_code}\n{res.stdout}\n{res.stderr}\n"
            )
            passed = res.exit_code == 0
            return ToolchainExecutionOutcome(
                passed=passed,
                exit_code=res.exit_code,
                duration_ms=res.duration_ms,
                summary=f"bats unit tests exit={res.exit_code}",
                raw_output=raw_out,
                artifact_name="bash_unit_tests.log",
                structured={
                    "toolchain": self.toolchain_id,
                    "docker_mode": self._docker_active(),
                    "runner": "bats",
                    "passed": passed,
                    "command": res.command,
                    "stdout": res.stdout[:4000],
                    "stderr": res.stderr[:4000],
                },
            )

        if not sh_tests:
            msg = f"No Bash test scripts found for target {target!r}."
            return ToolchainExecutionOutcome(
                passed=False,
                exit_code=1,
                duration_ms=int((time.monotonic() - start) * 1000),
                summary=msg,
                raw_output=msg + "\n",
                artifact_name="bash_unit_tests.log",
                structured={"toolchain": self.toolchain_id, "passed": False},
            )

        if not self._has_bash():
            msg = "bash executable not found on PATH."
            return ToolchainExecutionOutcome(
                passed=False,
                exit_code=127,
                duration_ms=0,
                summary=msg,
                raw_output=msg + "\n",
                artifact_name="bash_unit_tests.log",
                structured={"toolchain": self.toolchain_id, "passed": False},
            )

        logs: list[str] = []
        stdouts: list[str] = []
        stderrs: list[str] = []
        last_res: CommandResult | None = None
        exit_code = 0
        passed = True

        for rel_script in sh_tests:
            res = workspace.run_argv(
                self._wrap_argv(ws_root, ["bash", rel_script]),
                timeout_seconds=180,
                env_overrides=NON_INTERACTIVE_ENV,
            )
            last_res = res
            logs.append(
                f"$ {res.command}\nEXIT={res.exit_code}\n{res.stdout}\n{res.stderr}".strip()
            )
            if res.stdout:
                stdouts.append(res.stdout)
            if res.stderr:
                stderrs.append(res.stderr)
            if res.exit_code != 0:
                passed = False
                exit_code = res.exit_code
                break

        duration_ms = int((time.monotonic() - start) * 1000)
        return ToolchainExecutionOutcome(
            passed=passed,
            exit_code=exit_code,
            duration_ms=duration_ms,
            summary=f"bash unit tests ({len(sh_tests)} scripts) exit={exit_code}",
            raw_output="\n\n".join(logs) + "\n",
            artifact_name="bash_unit_tests.log",
            structured={
                "toolchain": self.toolchain_id,
                "docker_mode": self._docker_active(),
                "runner": "bash",
                "passed": passed,
                "command": last_res.command if last_res else "",
                "stdout": "\n".join(stdouts)[:4000],
                "stderr": "\n".join(stderrs)[:4000],
            },
        )

    def static_analysis(
        self, workspace: ExecutionWorkspace
    ) -> ToolchainExecutionOutcome:
        ws_root = Path(workspace.info().workspace_root).resolve()
        scripts = [
            f for f in workspace.list_files(".") if f.endswith(_SHELL_SCRIPT_EXTS)
        ]
        if scripts and self._has_tool(workspace, ws_root, "shellcheck"):
            argv = ["shellcheck", "-x", *scripts]
            res = workspace.run_argv(
                self._wrap_argv(ws_root, argv),
                timeout_seconds=180,
                env_overrides=NON_INTERACTIVE_ENV,
            )
            raw_out = (
                f"$ {res.command}\nEXIT={res.exit_code}\n{res.stdout}\n{res.stderr}\n"
            )
            passed = res.exit_code == 0
            return ToolchainExecutionOutcome(
                passed=passed,
                exit_code=res.exit_code,
                duration_ms=res.duration_ms,
                summary=f"bash static analysis (shellcheck) exit={res.exit_code}",
                raw_output=raw_out,
                artifact_name="bash_static_analysis.log",
                structured={
                    "toolchain": self.toolchain_id,
                    "docker_mode": self._docker_active(),
                    "passed": passed,
                    "command": res.command,
                    "stdout": res.stdout[:4000],
                    "stderr": res.stderr[:4000],
                },
            )

        fallback = self.build(workspace)
        structured: dict[str, Any] = dict(fallback.structured)
        structured["fallback"] = "bash_syntax_check"
        return ToolchainExecutionOutcome(
            passed=fallback.passed,
            exit_code=fallback.exit_code,
            duration_ms=fallback.duration_ms,
            summary=f"bash static analysis (bash -n fallback) exit={fallback.exit_code}",
            raw_output=fallback.raw_output,
            artifact_name="bash_static_analysis.log",
            structured=structured,
        )
