"""Shell, Build, Unit Test, and Static Analysis ToolProvider via ExecutionWorkspace (ADR-018)."""

from __future__ import annotations

import ast
import sys
import time
from pathlib import Path
from typing import Any

from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.domain.artifacts import ArtifactRef
from control_plane.domain.enums import AgentProfileName, Capability
from control_plane.memory.contracts import ProviderHealth
from control_plane.runtimes.contracts import CancelResult
from control_plane.tools.contracts import ToolDefinition, ToolExecutionContext, ToolResult
from control_plane.tools.workspace import ExecutionWorkspace


class ShellBuildTestToolProvider:
    def __init__(
        self,
        workspace: ExecutionWorkspace,
        artifact_store: MinioArtifactStore | None = None,
    ) -> None:
        self._workspace = workspace
        self._artifacts = artifact_store

    def provider_id(self) -> str:
        return "shell_build_test"

    def health(self) -> ProviderHealth:
        return ProviderHealth(provider_id=self.provider_id(), healthy=True)

    def capabilities(self) -> set[Capability]:
        return {
            Capability.SHELL,
            Capability.BUILD,
            Capability.UNIT_TEST,
            Capability.STATIC_ANALYSIS,
        }

    def tool_definitions(self, profile: AgentProfileName) -> list[ToolDefinition]:
        return [
            ToolDefinition(
                name="run_shell",
                canonical_name="run_shell",
                capability=Capability.SHELL,
                description="Run a policy-checked shell command in ExecutionWorkspace.",
                requires_idempotency_key=True,
                mutating=True,
            ),
            ToolDefinition(
                name="run_build",
                canonical_name="run_build",
                capability=Capability.BUILD,
                description="Verify Python syntax/package build inside ExecutionWorkspace.",
                mutating=False,
            ),
            ToolDefinition(
                name="run_unit_tests",
                canonical_name="run_unit_tests",
                capability=Capability.UNIT_TEST,
                description="Execute pytest unit tests inside ExecutionWorkspace.",
                mutating=False,
            ),
            ToolDefinition(
                name="run_static_analysis",
                canonical_name="run_static_analysis",
                capability=Capability.STATIC_ANALYSIS,
                description="Run deterministic Python AST/compile static analysis inside ExecutionWorkspace.",
                mutating=False,
            ),
        ]

    def execute(
        self,
        tool_name: str,
        typed_input: dict[str, Any],
        context: ToolExecutionContext,
    ) -> ToolResult:
        start = time.monotonic()
        artifact_refs: list[ArtifactRef] = []

        if tool_name == "run_shell":
            cmd = typed_input["command"]
            res = self._workspace.run_command(cmd)
            raw_out = f"$ {cmd}\nEXIT={res.exit_code}\n--- STDOUT ---\n{res.stdout}\n--- STDERR ---\n{res.stderr}\n"
            if self._artifacts is not None:
                artifact_refs.append(
                    self._artifacts.put_artifact(
                        task_id=context.task_id,
                        name="shell_output.log",
                        content=raw_out,
                        summary=f"Shell '{cmd}' exit={res.exit_code}",
                    )
                )
            return ToolResult(
                tool=tool_name,
                status="ok" if res.exit_code == 0 else "error",
                exit_code=res.exit_code,
                duration_ms=res.duration_ms,
                summary=f"Command exit={res.exit_code}",
                structured={"stdout": res.stdout[:4000], "stderr": res.stderr[:4000]},
                artifact_refs=artifact_refs,
            )

        if tool_name == "run_unit_tests":
            target = typed_input.get("target", "tests")
            resolved = self._workspace.resolve_path(target)
            ws_root = Path(self._workspace.info().workspace_root).resolve()
            rel_target = resolved.relative_to(ws_root).as_posix()
            res = self._workspace.run_argv([sys.executable, "-B", "-m", "pytest", rel_target, "-v"])
            raw_out = f"$ {res.command}\nEXIT={res.exit_code}\n{res.stdout}\n{res.stderr}\n"
            if self._artifacts is not None:
                artifact_refs.append(
                    self._artifacts.put_artifact(
                        task_id=context.task_id,
                        name="pytest_report.log",
                        content=raw_out,
                        summary=f"pytest {target} exit={res.exit_code}",
                    )
                )
            return ToolResult(
                tool=tool_name,
                status="ok" if res.exit_code == 0 else "error",
                exit_code=res.exit_code,
                duration_ms=res.duration_ms,
                summary=f"pytest exit={res.exit_code}",
                structured={"passed": res.exit_code == 0, "stdout": res.stdout[:4000], "stderr": res.stderr[:4000]},
                artifact_refs=artifact_refs,
            )

        if tool_name in {"run_build", "run_static_analysis"}:
            py_files = [f for f in self._workspace.list_files(".") if f.endswith(".py")]
            errors: list[str] = []
            for rel in py_files:
                src = self._workspace.read_text(rel)
                try:
                    ast.parse(src, filename=rel)
                except SyntaxError as exc:
                    errors.append(f"{rel}:{exc.lineno}: {exc.msg}")
            passed = len(errors) == 0
            report = f"Checked {len(py_files)} Python files; errors={errors}"
            if self._artifacts is not None:
                artifact_refs.append(
                    self._artifacts.put_artifact(
                        task_id=context.task_id,
                        name=f"{tool_name}.log",
                        content=report + "\n",
                        summary=report,
                    )
                )
            return ToolResult(
                tool=tool_name,
                status="ok" if passed else "error",
                exit_code=0 if passed else 1,
                duration_ms=int((time.monotonic() - start) * 1000),
                summary=report,
                structured={"passed": passed, "files_checked": len(py_files), "errors": errors},
                artifact_refs=artifact_refs,
            )

        return ToolResult(
            tool=tool_name,
            status="error",
            summary=f"Unknown tool {tool_name!r} for {self.provider_id()}",
        )

    def cancel(self, tool_call_id: str) -> CancelResult:
        return CancelResult(target_id=tool_call_id, cancelled=False, reason="subprocess already completed")
