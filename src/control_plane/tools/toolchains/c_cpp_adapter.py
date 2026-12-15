"""C (C11) and C++ (C++20) ToolchainAdapters supporting CMake, Make, and zero-config GCC/G++ (ADR-019)."""

from __future__ import annotations

import os
import re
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

_DEFAULT_GCC_IMAGE = "gcc:14-bookworm"
_BUILD_DIR = ".control-plane-build"
_INCLUDE_FLAGS = ["-I.", "-Iinclude", "-Isrc"]

_CPP_SOURCE_EXTS = (".cpp", ".cc", ".cxx")
_CPP_HEADER_EXTS = (".hpp", ".hh", ".hxx")
_C_SOURCE_EXTS = (".c",)
_C_HEADER_EXTS = (".h",)

_COMMENT_RE = re.compile(r"//.*?$|/\*.*?\*/", re.DOTALL | re.MULTILINE)
_MAIN_FN_RE = re.compile(r"\b(?:int|void|auto)\s+main\s*\(")
_MAKEFILE_TEST_TARGET_RE = re.compile(r"^(test|check)\s*:", re.MULTILINE)


class _BaseCCppToolchainAdapter:
    """Shared implementation for CToolchainAdapter and CppToolchainAdapter."""

    _toolchain_id: str
    _compiler: str
    _std_flag: str
    _cppcheck_lang: str
    _cppcheck_std: str
    _source_exts: tuple[str, ...]
    _header_exts: tuple[str, ...]

    def __init__(
        self,
        *,
        docker_mode: bool | None,
        image_override: str | None,
        image_env_var: str,
    ) -> None:
        self._docker_mode = docker_mode
        self._image_override = image_override
        self._image_env_var = image_env_var

    @property
    def toolchain_id(self) -> str:
        return self._toolchain_id

    def _docker_active(self) -> bool:
        return is_docker_active(resolve_docker_mode(self._docker_mode))

    def _wrap_argv(self, ws_root: Path, argv: list[str]) -> list[str]:
        image = self._image_override or os.getenv(
            self._image_env_var, _DEFAULT_GCC_IMAGE
        )
        return wrap_docker_argv(
            ws_root,
            argv,
            image=image,
            docker_active=self._docker_active(),
        )

    def _has_compiler(self) -> bool:
        if self._docker_active():
            return True
        return shutil.which(self._compiler) is not None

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

    @staticmethod
    def _ensure_build_dir(ws_root: Path) -> Path:
        build_dir = ws_root / _BUILD_DIR
        build_dir.mkdir(parents=True, exist_ok=True)
        gitignore = build_dir / ".gitignore"
        if not gitignore.is_file():
            gitignore.write_text("*\n", encoding="utf-8")
        return build_dir

    @staticmethod
    def _is_test_path(rel_posix: str) -> bool:
        p = Path(rel_posix)
        if any(part in {"tests", "test"} for part in p.parts[:-1]):
            return True
        stem = p.stem.lower()
        return (
            stem.startswith("test_")
            or stem.endswith("_test")
            or stem.endswith("_tests")
            or stem.endswith(".test")
        )

    @staticmethod
    def _defines_main(source_text: str) -> bool:
        stripped = _COMMENT_RE.sub(" ", source_text)
        return _MAIN_FN_RE.search(stripped) is not None

    def _classify_sources(
        self, workspace: ExecutionWorkspace
    ) -> tuple[list[str], list[str], list[str], list[str]]:
        """Return (lib_sources, main_sources, test_sources, headers)."""
        all_files = workspace.list_files(".")
        lib_sources: list[str] = []
        main_sources: list[str] = []
        test_sources: list[str] = []
        headers: list[str] = []

        for rel in all_files:
            if rel.endswith(self._source_exts):
                if self._is_test_path(rel):
                    test_sources.append(rel)
                else:
                    src_text = workspace.read_text(rel)
                    if self._defines_main(src_text):
                        main_sources.append(rel)
                    else:
                        lib_sources.append(rel)
            elif rel.endswith(self._header_exts):
                headers.append(rel)

        return lib_sources, main_sources, test_sources, headers

    @staticmethod
    def _find_makefile(ws_root: Path) -> Path | None:
        for name in ("GNUmakefile", "Makefile", "makefile"):
            candidate = ws_root / name
            if candidate.is_file():
                return candidate
        return None

    @staticmethod
    def _format_cmd_log(res: CommandResult) -> str:
        return f"$ {res.command}\nEXIT={res.exit_code}\n{res.stdout}\n{res.stderr}".strip()

    def install_dependencies(
        self, workspace: ExecutionWorkspace
    ) -> ToolchainExecutionOutcome:
        _ = workspace
        return ToolchainExecutionOutcome(
            passed=True,
            exit_code=0,
            duration_ms=0,
            summary=f"Skipped dependency install ({self.toolchain_id} system/container toolchain).",
            raw_output=f"No external package install required for {self.toolchain_id}.\n",
            artifact_name=f"{self.toolchain_id}_install_dependencies.log",
            structured={
                "toolchain": self.toolchain_id,
                "passed": True,
                "skipped": True,
            },
        )

    def _compile_lib_objects(
        self,
        workspace: ExecutionWorkspace,
        ws_root: Path,
        lib_sources: list[str],
        logs: list[str],
    ) -> tuple[bool, int, list[str], CommandResult | None]:
        self._ensure_build_dir(ws_root)
        obj_paths: list[str] = []
        last_res: CommandResult | None = None
        for idx, src in enumerate(lib_sources):
            obj_rel = f"{_BUILD_DIR}/obj_{idx}_{Path(src).stem}.o"
            argv = [
                self._compiler,
                self._std_flag,
                "-Wall",
                "-Wextra",
                *_INCLUDE_FLAGS,
                "-c",
                src,
                "-o",
                obj_rel,
            ]
            res = workspace.run_argv(
                self._wrap_argv(ws_root, argv),
                timeout_seconds=180,
                env_overrides=NON_INTERACTIVE_ENV,
            )
            last_res = res
            logs.append(self._format_cmd_log(res))
            if res.exit_code != 0:
                return False, res.exit_code, obj_paths, last_res
            obj_paths.append(obj_rel)
        return True, 0, obj_paths, last_res

    def build(self, workspace: ExecutionWorkspace) -> ToolchainExecutionOutcome:
        start = time.monotonic()
        ws_root = Path(workspace.info().workspace_root).resolve()
        logs: list[str] = []

        # Mode (a): CMakeLists.txt when cmake is available
        if (ws_root / "CMakeLists.txt").is_file() and self._has_tool(
            workspace, ws_root, "cmake"
        ):
            self._ensure_build_dir(ws_root)
            cfg_res = workspace.run_argv(
                self._wrap_argv(ws_root, ["cmake", "-S", ".", "-B", _BUILD_DIR]),
                timeout_seconds=300,
                env_overrides=NON_INTERACTIVE_ENV,
            )
            logs.append(self._format_cmd_log(cfg_res))
            if cfg_res.exit_code != 0:
                return self._build_outcome(
                    start=start,
                    passed=False,
                    exit_code=cfg_res.exit_code,
                    mode="cmake",
                    logs=logs,
                    last_res=cfg_res,
                    artifact_name=f"{self.toolchain_id}_build.log",
                    label="build",
                )
            bld_res = workspace.run_argv(
                self._wrap_argv(ws_root, ["cmake", "--build", _BUILD_DIR]),
                timeout_seconds=300,
                env_overrides=NON_INTERACTIVE_ENV,
            )
            logs.append(self._format_cmd_log(bld_res))
            return self._build_outcome(
                start=start,
                passed=bld_res.exit_code == 0,
                exit_code=bld_res.exit_code,
                mode="cmake",
                logs=logs,
                last_res=bld_res,
                artifact_name=f"{self.toolchain_id}_build.log",
                label="build",
            )

        # Mode (b): Makefile / GNUmakefile when make is available
        makefile = self._find_makefile(ws_root)
        if makefile is not None and self._has_tool(workspace, ws_root, "make"):
            make_res = workspace.run_argv(
                self._wrap_argv(ws_root, ["make"]),
                timeout_seconds=300,
                env_overrides=NON_INTERACTIVE_ENV,
            )
            logs.append(self._format_cmd_log(make_res))
            return self._build_outcome(
                start=start,
                passed=make_res.exit_code == 0,
                exit_code=make_res.exit_code,
                mode="make",
                logs=logs,
                last_res=make_res,
                artifact_name=f"{self.toolchain_id}_build.log",
                label="build",
            )

        # Mode (c): Direct zero-config compiler execution
        if not self._has_compiler():
            msg = f"{self._compiler} executable not found on PATH."
            return ToolchainExecutionOutcome(
                passed=False,
                exit_code=127,
                duration_ms=int((time.monotonic() - start) * 1000),
                summary=msg,
                raw_output=msg + "\n",
                artifact_name=f"{self.toolchain_id}_build.log",
                structured={"toolchain": self.toolchain_id, "passed": False},
            )

        lib_sources, main_sources, test_sources, headers = self._classify_sources(
            workspace
        )
        if not lib_sources and not main_sources and not test_sources and not headers:
            msg = f"No {self.toolchain_id} source files or build manifest found."
            return ToolchainExecutionOutcome(
                passed=False,
                exit_code=1,
                duration_ms=int((time.monotonic() - start) * 1000),
                summary=msg,
                raw_output=msg + "\n",
                artifact_name=f"{self.toolchain_id}_build.log",
                structured={"toolchain": self.toolchain_id, "passed": False},
            )

        self._ensure_build_dir(ws_root)
        last_res: CommandResult | None = None

        if main_sources:
            if len(main_sources) == 1:
                argv = [
                    self._compiler,
                    self._std_flag,
                    "-Wall",
                    "-Wextra",
                    *_INCLUDE_FLAGS,
                    *lib_sources,
                    main_sources[0],
                    "-lm",
                    "-o",
                    f"{_BUILD_DIR}/app",
                ]
                res = workspace.run_argv(
                    self._wrap_argv(ws_root, argv),
                    timeout_seconds=180,
                    env_overrides=NON_INTERACTIVE_ENV,
                )
                logs.append(self._format_cmd_log(res))
                return self._build_outcome(
                    start=start,
                    passed=res.exit_code == 0,
                    exit_code=res.exit_code,
                    mode="direct",
                    logs=logs,
                    last_res=res,
                    artifact_name=f"{self.toolchain_id}_build.log",
                    label="build",
                )

            ok, code, lib_objs, last_res = self._compile_lib_objects(
                workspace, ws_root, lib_sources, logs
            )
            if not ok:
                return self._build_outcome(
                    start=start,
                    passed=False,
                    exit_code=code,
                    mode="direct",
                    logs=logs,
                    last_res=last_res,
                    artifact_name=f"{self.toolchain_id}_build.log",
                    label="build",
                )
            for idx, main_src in enumerate(main_sources):
                out_bin = f"{_BUILD_DIR}/app_{idx}_{Path(main_src).stem}"
                argv = [
                    self._compiler,
                    self._std_flag,
                    "-Wall",
                    "-Wextra",
                    *_INCLUDE_FLAGS,
                    main_src,
                    *lib_objs,
                    "-lm",
                    "-o",
                    out_bin,
                ]
                res = workspace.run_argv(
                    self._wrap_argv(ws_root, argv),
                    timeout_seconds=180,
                    env_overrides=NON_INTERACTIVE_ENV,
                )
                last_res = res
                logs.append(self._format_cmd_log(res))
                if res.exit_code != 0:
                    return self._build_outcome(
                        start=start,
                        passed=False,
                        exit_code=res.exit_code,
                        mode="direct",
                        logs=logs,
                        last_res=res,
                        artifact_name=f"{self.toolchain_id}_build.log",
                        label="build",
                    )
            return self._build_outcome(
                start=start,
                passed=True,
                exit_code=0,
                mode="direct",
                logs=logs,
                last_res=last_res,
                artifact_name=f"{self.toolchain_id}_build.log",
                label="build",
            )

        if lib_sources:
            ok, code, _objs, last_res = self._compile_lib_objects(
                workspace, ws_root, lib_sources, logs
            )
            return self._build_outcome(
                start=start,
                passed=ok,
                exit_code=code,
                mode="direct",
                logs=logs,
                last_res=last_res,
                artifact_name=f"{self.toolchain_id}_build.log",
                label="build",
            )

        # Header-only library (with or without test sources): verify syntax/compilation
        check_targets = test_sources if test_sources else headers
        argv = [
            self._compiler,
            self._std_flag,
            "-fsyntax-only",
            "-Wall",
            "-Wextra",
            *_INCLUDE_FLAGS,
            *check_targets,
        ]
        res = workspace.run_argv(
            self._wrap_argv(ws_root, argv),
            timeout_seconds=180,
            env_overrides=NON_INTERACTIVE_ENV,
        )
        logs.append(self._format_cmd_log(res))
        return self._build_outcome(
            start=start,
            passed=res.exit_code == 0,
            exit_code=res.exit_code,
            mode="direct",
            logs=logs,
            last_res=res,
            artifact_name=f"{self.toolchain_id}_build.log",
            label="build",
        )

    def unit_test(
        self, workspace: ExecutionWorkspace, target: str = "tests"
    ) -> ToolchainExecutionOutcome:
        resolved = workspace.resolve_path(target)
        start = time.monotonic()
        ws_root = Path(workspace.info().workspace_root).resolve()
        logs: list[str] = []

        # Mode (a): CMake + CTest when CMakeLists.txt, cmake, and ctest are available
        if (
            (ws_root / "CMakeLists.txt").is_file()
            and self._has_tool(workspace, ws_root, "cmake")
            and self._has_tool(workspace, ws_root, "ctest")
        ):
            self._ensure_build_dir(ws_root)
            if not (ws_root / _BUILD_DIR / "CMakeCache.txt").is_file():
                cfg_res = workspace.run_argv(
                    self._wrap_argv(ws_root, ["cmake", "-S", ".", "-B", _BUILD_DIR]),
                    timeout_seconds=300,
                    env_overrides=NON_INTERACTIVE_ENV,
                )
                logs.append(self._format_cmd_log(cfg_res))
                if cfg_res.exit_code != 0:
                    return self._build_outcome(
                        start=start,
                        passed=False,
                        exit_code=cfg_res.exit_code,
                        mode="cmake",
                        logs=logs,
                        last_res=cfg_res,
                        artifact_name=f"{self.toolchain_id}_unit_tests.log",
                        label="unit tests",
                    )
            bld_res = workspace.run_argv(
                self._wrap_argv(ws_root, ["cmake", "--build", _BUILD_DIR]),
                timeout_seconds=300,
                env_overrides=NON_INTERACTIVE_ENV,
            )
            logs.append(self._format_cmd_log(bld_res))
            if bld_res.exit_code != 0:
                return self._build_outcome(
                    start=start,
                    passed=False,
                    exit_code=bld_res.exit_code,
                    mode="cmake",
                    logs=logs,
                    last_res=bld_res,
                    artifact_name=f"{self.toolchain_id}_unit_tests.log",
                    label="unit tests",
                )
            ctest_argv = [
                "ctest",
                "--test-dir",
                _BUILD_DIR,
                "--output-on-failure",
            ]
            if resolved.is_file():
                ctest_argv.extend(["-R", resolved.stem])
            ctest_res = workspace.run_argv(
                self._wrap_argv(ws_root, ctest_argv),
                timeout_seconds=300,
                env_overrides=NON_INTERACTIVE_ENV,
            )
            logs.append(self._format_cmd_log(ctest_res))
            return self._build_outcome(
                start=start,
                passed=ctest_res.exit_code == 0,
                exit_code=ctest_res.exit_code,
                mode="cmake",
                logs=logs,
                last_res=ctest_res,
                artifact_name=f"{self.toolchain_id}_unit_tests.log",
                label="unit tests",
            )

        # Mode (b): Makefile with explicit test/check target
        makefile = self._find_makefile(ws_root)
        if makefile is not None and self._has_tool(workspace, ws_root, "make"):
            mk_text = makefile.read_text(encoding="utf-8", errors="replace")
            match = _MAKEFILE_TEST_TARGET_RE.search(mk_text)
            if match is not None:
                target_name = match.group(1)
                mk_res = workspace.run_argv(
                    self._wrap_argv(ws_root, ["make", target_name]),
                    timeout_seconds=300,
                    env_overrides=NON_INTERACTIVE_ENV,
                )
                logs.append(self._format_cmd_log(mk_res))
                return self._build_outcome(
                    start=start,
                    passed=mk_res.exit_code == 0,
                    exit_code=mk_res.exit_code,
                    mode="make",
                    logs=logs,
                    last_res=mk_res,
                    artifact_name=f"{self.toolchain_id}_unit_tests.log",
                    label="unit tests",
                )

        # Mode (c): Direct zero-config test compilation & execution
        if not self._has_compiler():
            msg = f"{self._compiler} executable not found on PATH."
            return ToolchainExecutionOutcome(
                passed=False,
                exit_code=127,
                duration_ms=int((time.monotonic() - start) * 1000),
                summary=msg,
                raw_output=msg + "\n",
                artifact_name=f"{self.toolchain_id}_unit_tests.log",
                structured={"toolchain": self.toolchain_id, "passed": False},
            )

        lib_sources, _main_sources, all_test_sources, _headers = self._classify_sources(
            workspace
        )
        selected_tests = self._select_tests(
            workspace=workspace,
            ws_root=ws_root,
            resolved=resolved,
            all_test_sources=all_test_sources,
        )
        if not selected_tests:
            msg = f"No {self.toolchain_id} unit test sources found for target {target!r}."
            return ToolchainExecutionOutcome(
                passed=False,
                exit_code=1,
                duration_ms=int((time.monotonic() - start) * 1000),
                summary=msg,
                raw_output=msg + "\n",
                artifact_name=f"{self.toolchain_id}_unit_tests.log",
                structured={"toolchain": self.toolchain_id, "passed": False},
            )

        ok, code, lib_objs, last_res = self._compile_lib_objects(
            workspace, ws_root, lib_sources, logs
        )
        if not ok:
            return self._build_outcome(
                start=start,
                passed=False,
                exit_code=code,
                mode="direct",
                logs=logs,
                last_res=last_res,
                artifact_name=f"{self.toolchain_id}_unit_tests.log",
                label="unit tests",
            )

        for idx, test_src in enumerate(selected_tests):
            test_bin = f"{_BUILD_DIR}/test_{idx}_{Path(test_src).stem}"
            compile_argv = [
                self._compiler,
                self._std_flag,
                "-Wall",
                "-Wextra",
                *_INCLUDE_FLAGS,
                test_src,
                *lib_objs,
                "-lm",
                "-o",
                test_bin,
            ]
            comp_res = workspace.run_argv(
                self._wrap_argv(ws_root, compile_argv),
                timeout_seconds=180,
                env_overrides=NON_INTERACTIVE_ENV,
            )
            last_res = comp_res
            logs.append(self._format_cmd_log(comp_res))
            if comp_res.exit_code != 0:
                return self._build_outcome(
                    start=start,
                    passed=False,
                    exit_code=comp_res.exit_code,
                    mode="direct",
                    logs=logs,
                    last_res=comp_res,
                    artifact_name=f"{self.toolchain_id}_unit_tests.log",
                    label="unit tests",
                )

            exec_res = workspace.run_argv(
                self._wrap_argv(ws_root, [f"./{test_bin}"]),
                timeout_seconds=180,
                env_overrides=NON_INTERACTIVE_ENV,
            )
            last_res = exec_res
            logs.append(self._format_cmd_log(exec_res))
            if exec_res.exit_code != 0:
                return self._build_outcome(
                    start=start,
                    passed=False,
                    exit_code=exec_res.exit_code,
                    mode="direct",
                    logs=logs,
                    last_res=exec_res,
                    artifact_name=f"{self.toolchain_id}_unit_tests.log",
                    label="unit tests",
                )

        return self._build_outcome(
            start=start,
            passed=True,
            exit_code=0,
            mode="direct",
            logs=logs,
            last_res=last_res,
            artifact_name=f"{self.toolchain_id}_unit_tests.log",
            label="unit tests",
        )

    def _select_tests(
        self,
        *,
        workspace: ExecutionWorkspace,
        ws_root: Path,
        resolved: Path,
        all_test_sources: list[str],
    ) -> list[str]:
        if resolved.is_file():
            rel = resolved.relative_to(ws_root).as_posix()
            return [rel] if rel.endswith(self._source_exts) else []
        if resolved.is_dir():
            rel_dir = resolved.relative_to(ws_root).as_posix()
            if rel_dir == ".":
                return all_test_sources
            in_dir = [
                f
                for f in workspace.list_files(rel_dir)
                if f.endswith(self._source_exts)
            ]
            return in_dir
        return all_test_sources

    def static_analysis(
        self, workspace: ExecutionWorkspace
    ) -> ToolchainExecutionOutcome:
        ws_root = Path(workspace.info().workspace_root).resolve()
        lib_sources, main_sources, test_sources, headers = self._classify_sources(
            workspace
        )
        all_sources = [*lib_sources, *main_sources, *test_sources]
        check_files = all_sources if all_sources else headers
        if not check_files:
            msg = f"No {self.toolchain_id} files found for static analysis."
            return ToolchainExecutionOutcome(
                passed=False,
                exit_code=1,
                duration_ms=0,
                summary=msg,
                raw_output=msg + "\n",
                artifact_name=f"{self.toolchain_id}_static_analysis.log",
                structured={"toolchain": self.toolchain_id, "passed": False},
            )

        if self._has_tool(workspace, ws_root, "cppcheck"):
            argv = [
                "cppcheck",
                "--enable=warning,performance,portability",
                "--error-exitcode=1",
                "--inline-suppr",
                f"--language={self._cppcheck_lang}",
                f"--std={self._cppcheck_std}",
                "-Iinclude",
                "-Isrc",
                *check_files,
            ]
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
                summary=f"{self.toolchain_id} static analysis (cppcheck) exit={res.exit_code}",
                raw_output=raw_out,
                artifact_name=f"{self.toolchain_id}_static_analysis.log",
                structured={
                    "toolchain": self.toolchain_id,
                    "docker_mode": self._docker_active(),
                    "passed": passed,
                    "command": res.command,
                    "stdout": res.stdout[:4000],
                    "stderr": res.stderr[:4000],
                },
            )

        if not self._has_compiler():
            msg = f"{self._compiler} executable not found on PATH."
            return ToolchainExecutionOutcome(
                passed=False,
                exit_code=127,
                duration_ms=0,
                summary=msg,
                raw_output=msg + "\n",
                artifact_name=f"{self.toolchain_id}_static_analysis.log",
                structured={"toolchain": self.toolchain_id, "passed": False},
            )

        fallback_argv = [
            self._compiler,
            self._std_flag,
            "-fsyntax-only",
            "-Wall",
            "-Wextra",
            "-Werror",
            *_INCLUDE_FLAGS,
            *check_files,
        ]
        res = workspace.run_argv(
            self._wrap_argv(ws_root, fallback_argv),
            timeout_seconds=180,
            env_overrides=NON_INTERACTIVE_ENV,
        )
        raw_out = f"$ {res.command}\nEXIT={res.exit_code}\n{res.stdout}\n{res.stderr}\n"
        passed = res.exit_code == 0
        fallback_key = f"{self._compiler}_syntax_only"
        return ToolchainExecutionOutcome(
            passed=passed,
            exit_code=res.exit_code,
            duration_ms=res.duration_ms,
            summary=f"{self.toolchain_id} static analysis ({fallback_key} fallback) exit={res.exit_code}",
            raw_output=raw_out,
            artifact_name=f"{self.toolchain_id}_static_analysis.log",
            structured={
                "toolchain": self.toolchain_id,
                "docker_mode": self._docker_active(),
                "passed": passed,
                "fallback": fallback_key,
                "command": res.command,
                "stdout": res.stdout[:4000],
                "stderr": res.stderr[:4000],
            },
        )

    def _build_outcome(
        self,
        *,
        start: float,
        passed: bool,
        exit_code: int,
        mode: str,
        logs: list[str],
        last_res: CommandResult | None,
        artifact_name: str,
        label: str,
    ) -> ToolchainExecutionOutcome:
        duration_ms = int((time.monotonic() - start) * 1000)
        combined_stdout = "\n".join(logs)
        structured: dict[str, Any] = {
            "toolchain": self.toolchain_id,
            "docker_mode": self._docker_active(),
            "mode": mode,
            "passed": passed,
            "stdout": (last_res.stdout if last_res else combined_stdout)[:4000],
            "stderr": (last_res.stderr if last_res else "")[:4000],
        }
        if last_res is not None:
            structured["command"] = last_res.command
        return ToolchainExecutionOutcome(
            passed=passed,
            exit_code=exit_code,
            duration_ms=duration_ms,
            summary=f"{self.toolchain_id} {label} ({mode}) exit={exit_code}",
            raw_output="\n\n".join(logs) + "\n",
            artifact_name=artifact_name,
            structured=structured,
        )


class CToolchainAdapter(_BaseCCppToolchainAdapter):
    """C11 ToolchainAdapter supporting CMake, Make, and zero-config GCC (shell=False, optional Docker)."""

    _toolchain_id = "c"
    _compiler = "gcc"
    _std_flag = "-std=c11"
    _cppcheck_lang = "c"
    _cppcheck_std = "c11"
    _source_exts = _C_SOURCE_EXTS
    _header_exts = _C_HEADER_EXTS

    def __init__(
        self,
        docker_mode: bool | None = None,
        c_image: str | None = None,
    ) -> None:
        super().__init__(
            docker_mode=docker_mode,
            image_override=c_image,
            image_env_var="CONTROL_PLANE_C_IMAGE",
        )

    def detect(self, workspace: ExecutionWorkspace) -> bool:
        files = workspace.list_files(".")
        if any(f.endswith(_C_SOURCE_EXTS) for f in files):
            return True
        has_cpp = any(
            f.endswith((*_CPP_SOURCE_EXTS, *_CPP_HEADER_EXTS)) for f in files
        )
        return any(f.endswith(_C_HEADER_EXTS) for f in files) and not has_cpp


class CppToolchainAdapter(_BaseCCppToolchainAdapter):
    """C++20 ToolchainAdapter supporting CMake, Make, and zero-config G++ (shell=False, optional Docker)."""

    _toolchain_id = "cpp"
    _compiler = "g++"
    _std_flag = "-std=c++20"
    _cppcheck_lang = "c++"
    _cppcheck_std = "c++20"
    _source_exts = _CPP_SOURCE_EXTS
    _header_exts = (*_CPP_HEADER_EXTS, *_C_HEADER_EXTS)

    def __init__(
        self,
        docker_mode: bool | None = None,
        cpp_image: str | None = None,
    ) -> None:
        super().__init__(
            docker_mode=docker_mode,
            image_override=cpp_image,
            image_env_var="CONTROL_PLANE_CPP_IMAGE",
        )

    def detect(self, workspace: ExecutionWorkspace) -> bool:
        ws_root = Path(workspace.info().workspace_root).resolve()
        files = workspace.list_files(".")
        if any(f.endswith((*_CPP_SOURCE_EXTS, *_CPP_HEADER_EXTS)) for f in files):
            return True
        return (ws_root / "CMakeLists.txt").is_file() and not any(
            f.endswith(_C_SOURCE_EXTS) for f in files
        )
