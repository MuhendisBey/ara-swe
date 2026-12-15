"""Rust / Cargo ToolchainAdapter with optional Docker container isolation (ADR-019)."""

from __future__ import annotations

import os
import shutil
import tomllib
from pathlib import Path
from typing import Any

from control_plane.tools.toolchains.base import ToolchainExecutionOutcome
from control_plane.tools.toolchains.docker_runner import (
    NON_INTERACTIVE_ENV,
    is_docker_active,
    resolve_docker_mode,
    wrap_docker_argv,
)
from control_plane.tools.workspace import ExecutionWorkspace

_DEFAULT_RUST_IMAGE = "rust:1-slim-bookworm"
_DOCKER_CARGO_ENV = {"CARGO_HOME": "/tmp/cargo"}


class RustToolchainAdapter:
    """Safe subprocess-argv Rust/Cargo ToolchainAdapter (shell=False, optional Docker isolation)."""

    def __init__(
        self,
        docker_mode: bool | None = None,
        rust_image: str | None = None,
    ) -> None:
        self._docker_mode = docker_mode
        self._rust_image_override = rust_image

    @property
    def toolchain_id(self) -> str:
        return "rust"

    def _docker_active(self) -> bool:
        return is_docker_active(resolve_docker_mode(self._docker_mode))

    def _wrap_argv(self, ws_root: Path, argv: list[str]) -> list[str]:
        image = self._rust_image_override or os.getenv(
            "CONTROL_PLANE_RUST_IMAGE", _DEFAULT_RUST_IMAGE
        )
        return wrap_docker_argv(
            ws_root,
            argv,
            image=image,
            docker_active=self._docker_active(),
            extra_env=_DOCKER_CARGO_ENV,
        )

    def _has_cargo(self) -> bool:
        if self._docker_active():
            return True
        return shutil.which("cargo") is not None

    def detect(self, workspace: ExecutionWorkspace) -> bool:
        ws_root = Path(workspace.info().workspace_root).resolve()
        if (ws_root / "Cargo.toml").is_file():
            return True
        return any(f.endswith(".rs") for f in workspace.list_files("."))

    @staticmethod
    def _has_declared_dependencies(cargo_data: dict[str, Any]) -> bool:
        for section in (
            "dependencies",
            "dev-dependencies",
            "dev_dependencies",
            "build-dependencies",
            "build_dependencies",
        ):
            table = cargo_data.get(section)
            if isinstance(table, dict) and len(table) > 0:
                return True

        ws_section = cargo_data.get("workspace")
        if isinstance(ws_section, dict):
            ws_deps = ws_section.get("dependencies")
            if isinstance(ws_deps, dict) and len(ws_deps) > 0:
                return True

        target_section = cargo_data.get("target")
        if isinstance(target_section, dict):
            for target_cfg in target_section.values():
                if isinstance(target_cfg, dict):
                    for dep_key in (
                        "dependencies",
                        "dev-dependencies",
                        "dev_dependencies",
                        "build-dependencies",
                        "build_dependencies",
                    ):
                        dep_tbl = target_cfg.get(dep_key)
                        if isinstance(dep_tbl, dict) and len(dep_tbl) > 0:
                            return True
        return False

    def install_dependencies(
        self, workspace: ExecutionWorkspace
    ) -> ToolchainExecutionOutcome:
        ws_root = Path(workspace.info().workspace_root).resolve()
        cargo_toml = ws_root / "Cargo.toml"
        if not cargo_toml.is_file():
            return ToolchainExecutionOutcome(
                passed=True,
                exit_code=0,
                duration_ms=0,
                summary="Skipped dependency install (no Cargo.toml found).",
                raw_output="No Cargo.toml present; skipped.\n",
                artifact_name="rust_install_dependencies.log",
                structured={
                    "toolchain": self.toolchain_id,
                    "passed": True,
                    "skipped": True,
                },
            )

        try:
            cargo_data = tomllib.loads(cargo_toml.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as exc:
            msg = f"Invalid Cargo.toml: {exc}"
            return ToolchainExecutionOutcome(
                passed=False,
                exit_code=1,
                duration_ms=0,
                summary=msg,
                raw_output=msg + "\n",
                artifact_name="rust_install_dependencies.log",
                structured={"toolchain": self.toolchain_id, "passed": False},
            )

        if not self._has_declared_dependencies(cargo_data):
            return ToolchainExecutionOutcome(
                passed=True,
                exit_code=0,
                duration_ms=0,
                summary="Skipped cargo fetch (zero external dependencies declared).",
                raw_output="Cargo.toml has no external dependencies; skipped network cargo fetch.\n",
                artifact_name="rust_install_dependencies.log",
                structured={
                    "toolchain": self.toolchain_id,
                    "passed": True,
                    "skipped": True,
                    "reason": "zero_dependencies",
                },
            )

        if not self._has_cargo():
            msg = "cargo executable not found on PATH."
            return ToolchainExecutionOutcome(
                passed=False,
                exit_code=127,
                duration_ms=0,
                summary=msg,
                raw_output=msg + "\n",
                artifact_name="rust_install_dependencies.log",
                structured={"toolchain": self.toolchain_id, "passed": False},
            )

        argv = (
            ["cargo", "fetch", "--locked"]
            if (ws_root / "Cargo.lock").is_file()
            else ["cargo", "fetch"]
        )
        res = workspace.run_argv(
            self._wrap_argv(ws_root, argv),
            timeout_seconds=300,
            env_overrides=NON_INTERACTIVE_ENV,
        )
        raw_out = f"$ {res.command}\nEXIT={res.exit_code}\n{res.stdout}\n{res.stderr}\n"
        passed = res.exit_code == 0
        return ToolchainExecutionOutcome(
            passed=passed,
            exit_code=res.exit_code,
            duration_ms=res.duration_ms,
            summary=f"{' '.join(argv)} exit={res.exit_code}",
            raw_output=raw_out,
            artifact_name="rust_install_dependencies.log",
            structured={
                "toolchain": self.toolchain_id,
                "docker_mode": self._docker_active(),
                "passed": passed,
                "command": res.command,
                "stdout": res.stdout[:4000],
                "stderr": res.stderr[:4000],
            },
        )

    def build(self, workspace: ExecutionWorkspace) -> ToolchainExecutionOutcome:
        ws_root = Path(workspace.info().workspace_root).resolve()
        if not self._has_cargo():
            msg = "cargo executable not found on PATH."
            return ToolchainExecutionOutcome(
                passed=False,
                exit_code=127,
                duration_ms=0,
                summary=msg,
                raw_output=msg + "\n",
                artifact_name="rust_build.log",
                structured={"toolchain": self.toolchain_id, "passed": False},
            )

        argv = ["cargo", "build", "--all-targets"]
        res = workspace.run_argv(
            self._wrap_argv(ws_root, argv),
            timeout_seconds=300,
            env_overrides=NON_INTERACTIVE_ENV,
        )
        raw_out = f"$ {res.command}\nEXIT={res.exit_code}\n{res.stdout}\n{res.stderr}\n"
        passed = res.exit_code == 0
        return ToolchainExecutionOutcome(
            passed=passed,
            exit_code=res.exit_code,
            duration_ms=res.duration_ms,
            summary=f"rust build exit={res.exit_code}",
            raw_output=raw_out,
            artifact_name="rust_build.log",
            structured={
                "toolchain": self.toolchain_id,
                "docker_mode": self._docker_active(),
                "passed": passed,
                "command": res.command,
                "stdout": res.stdout[:4000],
                "stderr": res.stderr[:4000],
            },
        )

    def unit_test(
        self, workspace: ExecutionWorkspace, target: str = "tests"
    ) -> ToolchainExecutionOutcome:
        resolved = workspace.resolve_path(target)
        ws_root = Path(workspace.info().workspace_root).resolve()
        if not self._has_cargo():
            msg = "cargo executable not found on PATH."
            return ToolchainExecutionOutcome(
                passed=False,
                exit_code=127,
                duration_ms=0,
                summary=msg,
                raw_output=msg + "\n",
                artifact_name="rust_unit_tests.log",
                structured={"toolchain": self.toolchain_id, "passed": False},
            )

        rel = resolved.relative_to(ws_root)
        if (
            resolved.is_file()
            and rel.suffix == ".rs"
            and len(rel.parts) == 2
            and rel.parts[0] == "tests"
        ):
            argv = ["cargo", "test", "--test", resolved.stem]
        else:
            argv = ["cargo", "test"]

        res = workspace.run_argv(
            self._wrap_argv(ws_root, argv),
            timeout_seconds=300,
            env_overrides=NON_INTERACTIVE_ENV,
        )
        raw_out = f"$ {res.command}\nEXIT={res.exit_code}\n{res.stdout}\n{res.stderr}\n"
        passed = res.exit_code == 0
        return ToolchainExecutionOutcome(
            passed=passed,
            exit_code=res.exit_code,
            duration_ms=res.duration_ms,
            summary=f"rust unit tests exit={res.exit_code}",
            raw_output=raw_out,
            artifact_name="rust_unit_tests.log",
            structured={
                "toolchain": self.toolchain_id,
                "docker_mode": self._docker_active(),
                "passed": passed,
                "command": res.command,
                "stdout": res.stdout[:4000],
                "stderr": res.stderr[:4000],
            },
        )

    def static_analysis(
        self, workspace: ExecutionWorkspace
    ) -> ToolchainExecutionOutcome:
        ws_root = Path(workspace.info().workspace_root).resolve()
        if not self._has_cargo():
            msg = "cargo executable not found on PATH."
            return ToolchainExecutionOutcome(
                passed=False,
                exit_code=127,
                duration_ms=0,
                summary=msg,
                raw_output=msg + "\n",
                artifact_name="rust_static_analysis.log",
                structured={"toolchain": self.toolchain_id, "passed": False},
            )

        probe = workspace.run_argv(
            self._wrap_argv(ws_root, ["cargo", "clippy", "--version"]),
            timeout_seconds=60,
            env_overrides=NON_INTERACTIVE_ENV,
        )
        if probe.exit_code == 0:
            argv = ["cargo", "clippy", "--all-targets", "--", "-D", "warnings"]
            fallback_name: str | None = None
        else:
            argv = ["cargo", "check", "--all-targets"]
            fallback_name = "cargo_check"

        res = workspace.run_argv(
            self._wrap_argv(ws_root, argv),
            timeout_seconds=300,
            env_overrides=NON_INTERACTIVE_ENV,
        )
        raw_out = f"$ {res.command}\nEXIT={res.exit_code}\n{res.stdout}\n{res.stderr}\n"
        passed = res.exit_code == 0
        structured: dict[str, Any] = {
            "toolchain": self.toolchain_id,
            "docker_mode": self._docker_active(),
            "passed": passed,
            "command": res.command,
            "stdout": res.stdout[:4000],
            "stderr": res.stderr[:4000],
        }
        if fallback_name is not None:
            structured["fallback"] = fallback_name
        summary = (
            f"rust static analysis (cargo check fallback) exit={res.exit_code}"
            if fallback_name
            else f"rust static analysis (clippy) exit={res.exit_code}"
        )
        return ToolchainExecutionOutcome(
            passed=passed,
            exit_code=res.exit_code,
            duration_ms=res.duration_ms,
            summary=summary,
            raw_output=raw_out,
            artifact_name="rust_static_analysis.log",
            structured=structured,
        )
