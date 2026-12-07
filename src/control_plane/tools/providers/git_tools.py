"""Git ToolProvider operating strictly through ExecutionWorkspace (ADR-018)."""

from __future__ import annotations

import time
from typing import Any

from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.domain.artifacts import ArtifactRef
from control_plane.domain.enums import AgentProfileName, Capability
from control_plane.memory.contracts import ProviderHealth
from control_plane.runtimes.contracts import CancelResult
from control_plane.tools.contracts import ToolDefinition, ToolExecutionContext, ToolResult
from control_plane.tools.workspace import ExecutionWorkspace


class GitToolProvider:
    def __init__(
        self,
        workspace: ExecutionWorkspace,
        artifact_store: MinioArtifactStore | None = None,
    ) -> None:
        self._workspace = workspace
        self._artifacts = artifact_store

    def provider_id(self) -> str:
        return "git_workspace"

    def health(self) -> ProviderHealth:
        return ProviderHealth(provider_id=self.provider_id(), healthy=True)

    def capabilities(self) -> set[Capability]:
        return {Capability.GIT, Capability.GIT_DIFF}

    def tool_definitions(self, profile: AgentProfileName) -> list[ToolDefinition]:
        if profile == AgentProfileName.PLANNER:
            return []
        defs = [
            ToolDefinition(
                name="git_status",
                canonical_name="git_status",
                capability=Capability.GIT,
                description="Inspect workspace git branch and HEAD commit.",
                mutating=False,
            ),
            ToolDefinition(
                name="git_diff",
                canonical_name="git_diff",
                capability=Capability.GIT_DIFF,
                description="Inspect git diff against base branch.",
                mutating=False,
            ),
        ]
        if profile in {AgentProfileName.DEVELOPER}:
            defs.append(
                ToolDefinition(
                    name="git_commit",
                    canonical_name="git_commit",
                    capability=Capability.GIT,
                    description="Commit changes on the isolated task branch.",
                    requires_idempotency_key=True,
                    mutating=True,
                )
            )
        return defs

    def execute(
        self,
        tool_name: str,
        typed_input: dict[str, Any],
        context: ToolExecutionContext,
    ) -> ToolResult:
        start = time.monotonic()
        artifact_refs: list[ArtifactRef] = []

        if tool_name == "git_status":
            info = self._workspace.info()
            return ToolResult(
                tool=tool_name,
                status="ok",
                duration_ms=int((time.monotonic() - start) * 1000),
                summary=f"On branch {info.branch_name} @ {info.head_commit[:8]}",
                structured=info.model_dump(mode="json"),
            )

        if tool_name == "git_diff":
            diff_text = self._workspace.git_diff(base_ref=typed_input.get("base_ref"))
            if self._artifacts is not None:
                artifact_refs.append(
                    self._artifacts.put_artifact(
                        task_id=context.task_id,
                        name="git_diff.patch",
                        content=diff_text or "(empty diff)\n",
                        summary=f"Git diff ({len(diff_text)} chars)",
                    )
                )
            return ToolResult(
                tool=tool_name,
                status="ok",
                duration_ms=int((time.monotonic() - start) * 1000),
                summary=f"Git diff length={len(diff_text)} chars",
                structured={"diff": diff_text, "has_changes": bool(diff_text.strip())},
                artifact_refs=artifact_refs,
            )

        if tool_name == "git_commit":
            message = typed_input.get("message", f"Task {context.task_id} implementation")
            commit_sha = self._workspace.git_commit(message)
            return ToolResult(
                tool=tool_name,
                status="ok",
                duration_ms=int((time.monotonic() - start) * 1000),
                summary=f"Committed {commit_sha[:8]} on {self._workspace.info().branch_name}",
                structured={"commit_sha": commit_sha, "branch": self._workspace.info().branch_name},
            )

        return ToolResult(
            tool=tool_name,
            status="error",
            summary=f"Unknown tool {tool_name!r} for {self.provider_id()}",
        )

    def cancel(self, tool_call_id: str) -> CancelResult:
        return CancelResult(target_id=tool_call_id, cancelled=False, reason="synchronous git tool")
