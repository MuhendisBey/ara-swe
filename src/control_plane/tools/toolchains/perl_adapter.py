"""Perl 5 ToolchainAdapter supporting cpanm, prove, perlcritic, and strict syntax checks (ADR-019)."""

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

_DEFAULT_PERL_IMAGE = "perl:5.40-slim"
_PERL_MANIFESTS = ("cpanfile", "Makefile.PL", "Build.PL")
_PERL_CODE_EXTS = (".pm", ".pl")
_ALL_PERL_EXTS = (".pm", ".pl", ".t")


class PerlToolchainAdapter:
    """Safe subprocess-argv Perl ToolchainAdapter (shell=False, optional Docker isolation)."""

    def __init__(
        self,
        docker_mode: bool | None = None,
        perl_image: str | None = None,
    ) -> None:
        self._docker_mode = docker_mode
        self._perl_image_override = perl_image

    @property
    def toolchain_id(self) -> str:
        return "perl"

    def _docker_active(self) -> bool:
        return is_docker_active(resolve_docker_mode(self._docker_mode))

    def _wrap_argv(self, ws_root: Path, argv: list[str]) -> list[str]:
        image = self._perl_image_override or os.getenv(
            "CONTROL_PLANE_PERL_IMAGE", _DEFAULT_PERL_IMAGE
        )
        return wrap_docker_argv(
            ws_root,
            argv,
            image=image,
            docker_active=self._docker_active(),
        )

    def _has_perl(self) -> bool:
        if self._docker_active():
            return True
        return shutil.which("perl") is not None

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
        ws_root = Path(workspace.info().workspace_root).resolve()
        if any((ws_root / name).is_file() for name in _PERL_MANIFESTS):
            return True
        return any(f.endswith(_ALL_PERL_EXTS) for f in workspace.list_files("."))

    @staticmethod
    def _is_perl_test_file(rel_posix: str) -> bool:
        if rel_posix.endswith(".t"):
            return True
        if not rel_posix.endswith(".pl"):
            return False
        p = Path(rel_posix)
        if any(part in {"t", "tests", "test"} for part in p.parts[:-1]):
            return True
        stem = p.stem.lower()
        return stem.startswith("test_") or stem.endswith("_test")

    def install_dependencies(
        self, workspace: ExecutionWorkspace
    ) -> ToolchainExecutionOutcome:
        ws_root = Path(workspace.info().workspace_root).resolve()
        cpanfile = ws_root / "cpanfile"
        if not cpanfile.is_file() or not self._has_tool(workspace, ws_root, "cpanm"):
            reason = (
                "no_cpanfile" if not cpanfile.is_file() else "cpanm_unavailable"
            )
            return ToolchainExecutionOutcome(
                passed=True,
                exit_code=0,
                duration_ms=0,
                summary=f"Skipped Perl dependency install ({reason}).",
                raw_output=f"Skipped cpanm install ({reason}).\n",
                artifact_name="perl_install_dependencies.log",
                structured={
                    "toolchain": self.toolchain_id,
                    "passed": True,
                    "skipped": True,
                    "reason": reason,
                },
            )

        argv = ["cpanm", "--installdeps", "--notest", "."]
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
            summary=f"cpanm --installdeps exit={res.exit_code}",
            raw_output=raw_out,
            artifact_name="perl_install_dependencies.log",
            structured={
                "toolchain": self.toolchain_id,
                "docker_mode": self._docker_active(),
                "passed": passed,
                "command": res.command,
                "stdout": res.stdout[:4000],
                "stderr": res.stderr[:4000],
            },
        )

    def _run_perl_compile_check(
        self,
        workspace: ExecutionWorkspace,
        *,
        extra_flags: list[str],
        artifact_name: str,
        summary_prefix: str,
        fallback_tag: str | None = None,
    ) -> ToolchainExecutionOutcome:
        start = time.monotonic()
        ws_root = Path(workspace.info().workspace_root).resolve()
        if not self._has_perl():
            msg = "perl executable not found on PATH."
            return ToolchainExecutionOutcome(
                passed=False,
                exit_code=127,
                duration_ms=0,
                summary=msg,
                raw_output=msg + "\n",
                artifact_name=artifact_name,
                structured={"toolchain": self.toolchain_id, "passed": False},
            )

        all_files = workspace.list_files(".")
        code_files = [f for f in all_files if f.endswith(_PERL_CODE_EXTS)]
        targets = (
            code_files
            if code_files
            else [f for f in all_files if f.endswith(_ALL_PERL_EXTS)]
        )
        if not targets:
            msg = "No Perl files (.pm/.pl/.t) found in workspace."
            return ToolchainExecutionOutcome(
                passed=False,
                exit_code=1,
                duration_ms=0,
                summary=msg,
                raw_output=msg + "\n",
                artifact_name=artifact_name,
                structured={"toolchain": self.toolchain_id, "passed": False},
            )

        logs: list[str] = []
        stdouts: list[str] = []
        stderrs: list[str] = []
        last_res: CommandResult | None = None
        passed = True
        exit_code = 0

        for rel_file in targets:
            argv = ["perl", "-Ilib", *extra_flags, "-c", rel_file]
            res = workspace.run_argv(
                self._wrap_argv(ws_root, argv),
                timeout_seconds=120,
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
        structured: dict[str, Any] = {
            "toolchain": self.toolchain_id,
            "docker_mode": self._docker_active(),
            "passed": passed,
            "files_checked": len(targets),
            "command": last_res.command if last_res else "",
            "stdout": "\n".join(stdouts)[:4000],
            "stderr": "\n".join(stderrs)[:4000],
        }
        if fallback_tag is not None:
            structured["fallback"] = fallback_tag
        return ToolchainExecutionOutcome(
            passed=passed,
            exit_code=exit_code,
            duration_ms=duration_ms,
            summary=f"{summary_prefix} ({len(targets)} files) exit={exit_code}",
            raw_output="\n\n".join(logs) + "\n",
            artifact_name=artifact_name,
            structured=structured,
        )

    def build(self, workspace: ExecutionWorkspace) -> ToolchainExecutionOutcome:
        return self._run_perl_compile_check(
            workspace,
            extra_flags=[],
            artifact_name="perl_build.log",
            summary_prefix="perl syntax build",
        )

    def unit_test(
        self, workspace: ExecutionWorkspace, target: str = "tests"
    ) -> ToolchainExecutionOutcome:
        resolved = workspace.resolve_path(target)
        start = time.monotonic()
        ws_root = Path(workspace.info().workspace_root).resolve()

        if target == "tests" and not resolved.exists() and (ws_root / "t").exists():
            resolved = workspace.resolve_path("t")

        rel_target = resolved.relative_to(ws_root).as_posix()
        has_prove = self._has_tool(workspace, ws_root, "prove")

        if resolved.exists() and has_prove:
            use_prove_dir = False
            if resolved.is_file():
                use_prove_dir = True
            elif resolved.is_dir():
                scoped = workspace.list_files(rel_target)
                use_prove_dir = any(f.endswith(".t") for f in scoped)

            if use_prove_dir:
                argv = (
                    ["prove", "-l", rel_target]
                    if resolved.is_file()
                    else ["prove", "-lr", rel_target]
                )
                # Keep exact ["prove", "-l", rel_target] when directory has flat .t files
                if resolved.is_dir():
                    scoped_t = [
                        f for f in workspace.list_files(rel_target) if f.endswith(".t")
                    ]
                    has_nested = any(
                        len(Path(f).relative_to(rel_target if rel_target != "." else "").parts) > 1
                        for f in scoped_t
                    ) if rel_target != "." else any(len(Path(f).parts) > 1 for f in scoped_t)
                    argv = (
                        ["prove", "-lr", rel_target]
                        if has_nested
                        else ["prove", "-l", rel_target]
                    )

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
                    summary=f"perl prove exit={res.exit_code}",
                    raw_output=raw_out,
                    artifact_name="perl_unit_tests.log",
                    structured={
                        "toolchain": self.toolchain_id,
                        "docker_mode": self._docker_active(),
                        "runner": "prove",
                        "passed": passed,
                        "command": res.command,
                        "stdout": res.stdout[:4000],
                        "stderr": res.stderr[:4000],
                    },
                )

        if not self._has_perl():
            msg = "perl executable not found on PATH."
            return ToolchainExecutionOutcome(
                passed=False,
                exit_code=127,
                duration_ms=0,
                summary=msg,
                raw_output=msg + "\n",
                artifact_name="perl_unit_tests.log",
                structured={"toolchain": self.toolchain_id, "passed": False},
            )

        if resolved.is_file():
            test_files = [rel_target]
        elif resolved.is_dir():
            test_files = [
                f
                for f in workspace.list_files(rel_target)
                if self._is_perl_test_file(f)
            ]
        else:
            test_files = [
                f for f in workspace.list_files(".") if self._is_perl_test_file(f)
            ]

        if not test_files:
            msg = f"No Perl test files (.t/*_test.pl) found for target {target!r}."
            return ToolchainExecutionOutcome(
                passed=False,
                exit_code=1,
                duration_ms=int((time.monotonic() - start) * 1000),
                summary=msg,
                raw_output=msg + "\n",
                artifact_name="perl_unit_tests.log",
                structured={"toolchain": self.toolchain_id, "passed": False},
            )

        logs: list[str] = []
        stdouts: list[str] = []
        stderrs: list[str] = []
        last_res: CommandResult | None = None
        passed = True
        exit_code = 0

        for rel_test in test_files:
            res = workspace.run_argv(
                self._wrap_argv(ws_root, ["perl", "-Ilib", rel_test]),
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
            summary=f"perl unit tests ({len(test_files)} files) exit={exit_code}",
            raw_output="\n\n".join(logs) + "\n",
            artifact_name="perl_unit_tests.log",
            structured={
                "toolchain": self.toolchain_id,
                "docker_mode": self._docker_active(),
                "runner": "perl",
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
        all_files = workspace.list_files(".")
        code_files = [f for f in all_files if f.endswith(_PERL_CODE_EXTS)]
        targets = (
            code_files
            if code_files
            else [f for f in all_files if f.endswith(_ALL_PERL_EXTS)]
        )

        if targets and self._has_tool(workspace, ws_root, "perlcritic"):
            argv = ["perlcritic", *targets]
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
                summary=f"perl static analysis (perlcritic) exit={res.exit_code}",
                raw_output=raw_out,
                artifact_name="perl_static_analysis.log",
                structured={
                    "toolchain": self.toolchain_id,
                    "docker_mode": self._docker_active(),
                    "passed": passed,
                    "command": res.command,
                    "stdout": res.stdout[:4000],
                    "stderr": res.stderr[:4000],
                },
            )

        return self._run_perl_compile_check(
            workspace,
            extra_flags=["-Mstrict", "-Mwarnings"],
            artifact_name="perl_static_analysis.log",
            summary_prefix="perl static analysis (strict/warnings fallback)",
            fallback_tag="perl_strict_warnings_syntax",
        )
