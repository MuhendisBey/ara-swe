"""Python ToolchainAdapter refactored from ShellBuildTestToolProvider (ADR-018, ADR-019)."""

from __future__ import annotations

import ast
import sys
import time
from pathlib import Path

from control_plane.tools.toolchains.base import ToolchainExecutionOutcome
from control_plane.tools.workspace import ExecutionWorkspace


class PythonToolchainAdapter:
    """Deterministic Python AST + pytest + venv-aware ToolchainAdapter."""

    @property
    def toolchain_id(self) -> str:
        return "python"

    def detect(self, workspace: ExecutionWorkspace) -> bool:
        ws_root = Path(workspace.info().workspace_root).resolve()
        if (ws_root / "pyproject.toml").is_file() or (ws_root / "setup.py").is_file():
            return True
        return any(f.endswith(".py") for f in workspace.list_files("."))

    @staticmethod
    def _resolve_python_executable(ws_root: Path) -> str:
        venv_python = ws_root / ".venv" / "bin" / "python"
        if venv_python.is_file():
            return str(venv_python)
        return sys.executable

    def install_dependencies(
        self, workspace: ExecutionWorkspace
    ) -> ToolchainExecutionOutcome:
        ws_root = Path(workspace.info().workspace_root).resolve()
        py_exe = self._resolve_python_executable(ws_root)
        if (ws_root / "pyproject.toml").is_file():
            argv = [py_exe, "-m", "pip", "install", "-e", "."]
        elif (ws_root / "requirements.txt").is_file():
            argv = [py_exe, "-m", "pip", "install", "-r", "requirements.txt"]
        else:
            return ToolchainExecutionOutcome(
                passed=True,
                exit_code=0,
                duration_ms=0,
                summary="Skipped dependency install (no pyproject.toml or requirements.txt).",
                raw_output="No Python dependency manifest found; skipped.\n",
                artifact_name="python_install_dependencies.log",
                structured={"toolchain": self.toolchain_id, "passed": True, "skipped": True},
            )

        res = workspace.run_argv(argv)
        raw_out = f"$ {res.command}\nEXIT={res.exit_code}\n{res.stdout}\n{res.stderr}\n"
        passed = res.exit_code == 0
        return ToolchainExecutionOutcome(
            passed=passed,
            exit_code=res.exit_code,
            duration_ms=res.duration_ms,
            summary=f"pip install exit={res.exit_code}",
            raw_output=raw_out,
            artifact_name="python_install_dependencies.log",
            structured={
                "toolchain": self.toolchain_id,
                "passed": passed,
                "stdout": res.stdout[:4000],
                "stderr": res.stderr[:4000],
            },
        )

    def _run_ast_check(
        self, workspace: ExecutionWorkspace, *, tool_name: str
    ) -> ToolchainExecutionOutcome:
        start = time.monotonic()
        py_files = [f for f in workspace.list_files(".") if f.endswith(".py")]
        errors: list[str] = []
        for rel in py_files:
            src = workspace.read_text(rel)
            try:
                ast.parse(src, filename=rel)
            except SyntaxError as exc:
                errors.append(f"{rel}:{exc.lineno}: {exc.msg}")
        passed = len(errors) == 0
        report = f"Checked {len(py_files)} Python files; errors={errors}"
        return ToolchainExecutionOutcome(
            passed=passed,
            exit_code=0 if passed else 1,
            duration_ms=int((time.monotonic() - start) * 1000),
            summary=report,
            raw_output=report + "\n",
            artifact_name=f"{tool_name}.log",
            structured={
                "toolchain": self.toolchain_id,
                "passed": passed,
                "files_checked": len(py_files),
                "errors": errors,
            },
        )

    def build(self, workspace: ExecutionWorkspace) -> ToolchainExecutionOutcome:
        return self._run_ast_check(workspace, tool_name="run_build")

    def static_analysis(self, workspace: ExecutionWorkspace) -> ToolchainExecutionOutcome:
        return self._run_ast_check(workspace, tool_name="run_static_analysis")

    def unit_test(
        self, workspace: ExecutionWorkspace, target: str = "tests"
    ) -> ToolchainExecutionOutcome:
        resolved = workspace.resolve_path(target)
        ws_root = Path(workspace.info().workspace_root).resolve()
        rel_target = resolved.relative_to(ws_root).as_posix()
        py_exe = self._resolve_python_executable(ws_root)
        res = workspace.run_argv([py_exe, "-B", "-m", "pytest", rel_target, "-v"])
        raw_out = f"$ {res.command}\nEXIT={res.exit_code}\n{res.stdout}\n{res.stderr}\n"
        passed = res.exit_code == 0
        return ToolchainExecutionOutcome(
            passed=passed,
            exit_code=res.exit_code,
            duration_ms=res.duration_ms,
            summary=f"pytest exit={res.exit_code}",
            raw_output=raw_out,
            artifact_name="pytest_report.log",
            structured={
                "toolchain": self.toolchain_id,
                "passed": passed,
                "stdout": res.stdout[:4000],
                "stderr": res.stderr[:4000],
            },
        )
