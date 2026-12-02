"""Filesystem ToolProvider operating strictly through ExecutionWorkspace (ADR-018)."""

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


class FilesystemToolProvider:
    def __init__(
        self,
        workspace: ExecutionWorkspace,
        artifact_store: MinioArtifactStore | None = None,
    ) -> None:
        self._workspace = workspace
        self._artifacts = artifact_store

    def provider_id(self) -> str:
        return "filesystem_workspace"

    def health(self) -> ProviderHealth:
        return ProviderHealth(provider_id=self.provider_id(), healthy=True)

    def capabilities(self) -> set[Capability]:
        return {Capability.CODE_READ, Capability.CODE_WRITE}

    def tool_definitions(self, profile: AgentProfileName) -> list[ToolDefinition]:
        defs = [
            ToolDefinition(
                name="code_read",
                canonical_name="code_read",
                capability=Capability.CODE_READ,
                description="Read a file inside the isolated ExecutionWorkspace.",
                mutating=False,
            ),
            ToolDefinition(
                name="list_files",
                canonical_name="list_files",
                capability=Capability.CODE_READ,
                description="List files inside the isolated ExecutionWorkspace.",
                mutating=False,
            ),
        ]
        if profile in {AgentProfileName.DEVELOPER}:
            defs.append(
                ToolDefinition(
                    name="code_write",
                    canonical_name="code_write",
                    capability=Capability.CODE_WRITE,
                    description="Write or update a file inside the isolated ExecutionWorkspace.",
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

        if tool_name == "code_read":
            rel_path = typed_input["path"]
            content = self._workspace.read_text(rel_path)
            if self._artifacts is not None and len(content) > 4096:
                artifact_refs.append(
                    self._artifacts.put_artifact(
                        task_id=context.task_id,
                        name=f"read_{rel_path.replace('/', '_')}.txt",
                        content=content,
                        summary=f"Read {rel_path} ({len(content)} chars)",
                    )
                )
            return ToolResult(
                tool=tool_name,
                status="ok",
                duration_ms=int((time.monotonic() - start) * 1000),
                summary=f"Read {rel_path} ({len(content)} chars)",
                structured={"path": rel_path, "content": content},
                artifact_refs=artifact_refs,
            )

        if tool_name == "list_files":
            subdir = typed_input.get("subdir", ".")
            files = self._workspace.list_files(subdir)
            return ToolResult(
                tool=tool_name,
                status="ok",
                duration_ms=int((time.monotonic() - start) * 1000),
                summary=f"Listed {len(files)} files in {subdir}",
                structured={"files": files},
            )

        if tool_name == "code_write":
            rel_path = typed_input["path"]
            content = typed_input["content"]
            written = self._workspace.write_text(rel_path, content)
            if self._artifacts is not None:
                artifact_refs.append(
                    self._artifacts.put_artifact(
                        task_id=context.task_id,
                        name=f"write_{rel_path.replace('/', '_')}.txt",
                        content=content,
                        summary=f"Wrote {rel_path} ({len(content)} chars)",
                    )
                )
            return ToolResult(
                tool=tool_name,
                status="ok",
                duration_ms=int((time.monotonic() - start) * 1000),
                summary=f"Wrote {rel_path}",
                structured={"path": rel_path, "resolved": str(written)},
                artifact_refs=artifact_refs,
            )

        return ToolResult(
            tool=tool_name,
            status="error",
            summary=f"Unknown tool {tool_name!r} for {self.provider_id()}",
        )

    def cancel(self, tool_call_id: str) -> CancelResult:
        return CancelResult(target_id=tool_call_id, cancelled=False, reason="synchronous fs tool")
