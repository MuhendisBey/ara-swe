"""Shell, Build, Unit Test, and Static Analysis ToolProvider delegating to ToolchainRegistry (ADR-018, ADR-019)."""

from __future__ import annotations

import subprocess
from typing import Any

from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.domain.artifacts import ArtifactRef
from control_plane.domain.enums import AgentProfileName, Capability
from control_plane.memory.contracts import ProviderHealth
from control_plane.runtimes.contracts import CancelResult
from control_plane.tools.contracts import ToolDefinition, ToolExecutionContext, ToolResult
from control_plane.tools.quality_gates import evaluate_workspace_quality_gates
from control_plane.tools.toolchains import (
    ToolchainExecutionOutcome,
    ToolchainRegistry,
    build_default_toolchain_registry,
)
from control_plane.tools.workspace import ExecutionWorkspace


class ShellBuildTestToolProvider:
    def __init__(
        self,
        workspace: ExecutionWorkspace,
        artifact_store: MinioArtifactStore | None = None,
        *,
        toolchain_registry: ToolchainRegistry | None = None,
        explicit_toolchain: str | None = None,
    ) -> None:
        self._workspace = workspace
        self._artifacts = artifact_store
        self._toolchains = toolchain_registry or build_default_toolchain_registry()
        self._explicit_toolchain = explicit_toolchain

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
        if profile == AgentProfileName.PLANNER:
            return []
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
                name="install_dependencies",
                canonical_name="install_dependencies",
                capability=Capability.BUILD,
                description="Install workspace dependencies using the detected project toolchain (Python, TypeScript, Rust, C, C++, Bash, Perl).",
                requires_idempotency_key=True,
                mutating=True,
            ),
            ToolDefinition(
                name="run_build",
                canonical_name="run_build",
                capability=Capability.BUILD,
                description="Verify project build and typecheck inside ExecutionWorkspace using the detected toolchain.",
                mutating=False,
            ),
            ToolDefinition(
                name="run_unit_tests",
                canonical_name="run_unit_tests",
                capability=Capability.UNIT_TEST,
                description="Execute unit tests inside ExecutionWorkspace using the detected toolchain.",
                mutating=False,
            ),
            ToolDefinition(
                name="run_static_analysis",
                canonical_name="run_static_analysis",
                capability=Capability.STATIC_ANALYSIS,
                description="Run deterministic static analysis / lint inside ExecutionWorkspace using the detected toolchain.",
                mutating=False,
            ),
        ]

    def _outcome_to_tool_result(
        self,
        *,
        tool_name: str,
        outcome: ToolchainExecutionOutcome,
        context: ToolExecutionContext,
    ) -> ToolResult:
        artifact_refs: list[ArtifactRef] = []
        if self._artifacts is not None:
            artifact_refs.append(
                self._artifacts.put_artifact(
                    task_id=context.task_id,
                    name=outcome.artifact_name,
                    content=outcome.raw_output,
                    summary=outcome.summary,
                )
            )
        return ToolResult(
            tool=tool_name,
            status="ok" if outcome.passed else "error",
            exit_code=outcome.exit_code,
            duration_ms=outcome.duration_ms,
            summary=outcome.summary,
            structured=outcome.structured,
            artifact_refs=artifact_refs,
        )

    def execute(
        self,
        tool_name: str,
        typed_input: dict[str, Any],
        context: ToolExecutionContext,
    ) -> ToolResult:
        artifact_refs: list[ArtifactRef] = []

        if tool_name == "run_shell":
            cmd = str(typed_input.get("command") or typed_input.get("input") or "").strip()
            if not cmd:
                return ToolResult(
                    tool=tool_name,
                    status="error",
                    exit_code=2,
                    summary="Missing non-empty 'command' argument for run_shell",
                )
            try:
                res = self._workspace.run_command(cmd)
            except subprocess.TimeoutExpired as exc:
                return ToolResult(
                    tool=tool_name,
                    status="error",
                    exit_code=124,
                    retryable=True,
                    summary=f"Shell command timed out after {exc.timeout}s: {cmd[:120]}",
                )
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

        if tool_name in {
            "install_dependencies",
            "run_build",
            "run_unit_tests",
            "run_static_analysis",
        }:
            adapter = self._toolchains.resolve(
                self._workspace,
                explicit_toolchain=self._explicit_toolchain,
            )
            try:
                if tool_name == "install_dependencies":
                    outcome = adapter.install_dependencies(self._workspace)
                elif tool_name == "run_build":
                    outcome = adapter.build(self._workspace)
                elif tool_name == "run_unit_tests":
                    target = str(typed_input.get("target", "tests"))
                    outcome = adapter.unit_test(self._workspace, target=target)
                else:
                    outcome = adapter.static_analysis(self._workspace)
                    gate_report = evaluate_workspace_quality_gates(self._workspace)
                    if gate_report is not None:
                        merged_passed = outcome.passed and gate_report.passed
                        merged_exit = (
                            outcome.exit_code
                            if outcome.exit_code != 0
                            else (0 if gate_report.passed else 1)
                        )
                        merged_summary = (
                            outcome.summary
                            if gate_report.passed
                            else f"{outcome.summary}; {gate_report.summary}"
                        )
                        merged_raw = (
                            f"{outcome.raw_output.rstrip()}\n\n"
                            f"--- Declarative Quality Gates ({gate_report.loaded_from}) ---\n"
                            f"{gate_report.raw_output}"
                        )
                        merged_structured = dict(outcome.structured)
                        merged_structured["passed"] = merged_passed
                        merged_structured["quality_gates"] = gate_report.model_dump(mode="json")
                        outcome = ToolchainExecutionOutcome(
                            passed=merged_passed,
                            exit_code=merged_exit,
                            duration_ms=outcome.duration_ms,
                            summary=merged_summary,
                            raw_output=merged_raw,
                            artifact_name=outcome.artifact_name,
                            structured=merged_structured,
                        )
            except subprocess.TimeoutExpired as exc:
                return ToolResult(
                    tool=tool_name,
                    status="error",
                    exit_code=124,
                    retryable=True,
                    summary=f"{tool_name} timed out after {exc.timeout}s",
                )
            return self._outcome_to_tool_result(
                tool_name=tool_name,
                outcome=outcome,
                context=context,
            )

        return ToolResult(
            tool=tool_name,
            status="error",
            summary=f"Unknown tool {tool_name!r} for {self.provider_id()}",
        )

    def cancel(self, tool_call_id: str) -> CancelResult:
        return CancelResult(target_id=tool_call_id, cancelled=False, reason="subprocess already completed")
