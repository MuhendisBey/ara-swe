"""Filesystem ToolProvider operating strictly through ExecutionWorkspace (ADR-018)."""

from __future__ import annotations

import fnmatch
import os
import re
import time
from typing import Any

from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.domain.artifacts import ArtifactRef
from control_plane.domain.enums import AgentProfileName, Capability
from control_plane.memory.contracts import ProviderHealth
from control_plane.runtimes.contracts import CancelResult
from control_plane.tools.contracts import ToolDefinition, ToolExecutionContext, ToolResult
from control_plane.tools.workspace import ExecutionWorkspace

_MAX_READ_LINES = 300
_MAX_READ_CHARS = 24_000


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
                description=(
                    "Read up to 300 lines of a file inside the isolated ExecutionWorkspace. "
                    "Omit start_line/end_line to read lines 1-300 in one call, or request wide 150-300 line blocks instead of repeated small chunks."
                ),
                mutating=False,
                self_bounded_output=True,
            ),
            ToolDefinition(
                name="code_search",
                canonical_name="code_search",
                capability=Capability.CODE_READ,
                description="Search workspace files using regex or literal text without shell calls.",
                mutating=False,
                self_bounded_output=True,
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
            defs.extend(
                [
                    ToolDefinition(
                        name="code_write",
                        canonical_name="code_write",
                        capability=Capability.CODE_WRITE,
                        description="Write or overwrite a file inside the isolated ExecutionWorkspace.",
                        requires_idempotency_key=True,
                        mutating=True,
                    ),
                    ToolDefinition(
                        name="code_edit",
                        canonical_name="code_edit",
                        capability=Capability.CODE_WRITE,
                        description="Surgically replace exact target text in an existing file (fails closed if missing or ambiguous).",
                        requires_idempotency_key=True,
                        mutating=True,
                    ),
                ]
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
            lines = content.splitlines()
            total_lines = len(lines)
            raw_start = typed_input.get("start_line")
            raw_end = typed_input.get("end_line")
            eff_start = max(1, int(raw_start)) if raw_start is not None else 1
            if total_lines == 0:
                sliced_text = ""
                actual_end = 0
                is_truncated = False
                next_start = None
            else:
                eff_start = min(eff_start, total_lines)
                req_end = int(raw_end) if raw_end is not None else (eff_start + _MAX_READ_LINES - 1)
                capped_end = min(total_lines, max(eff_start, min(req_end, eff_start + _MAX_READ_LINES - 1)))
                window_lines = lines[eff_start - 1 : capped_end]
                while len(window_lines) > 1 and len("\n".join(window_lines)) > _MAX_READ_CHARS:
                    window_lines.pop()
                sliced_text = "\n".join(window_lines)
                if len(sliced_text) > _MAX_READ_CHARS:
                    sliced_text = sliced_text[:_MAX_READ_CHARS]
                actual_end = eff_start + len(window_lines) - 1
                is_truncated = actual_end < total_lines or len(content) > len(sliced_text)
                next_start = actual_end + 1 if actual_end < total_lines else None
            return ToolResult(
                tool=tool_name,
                status="ok",
                duration_ms=int((time.monotonic() - start) * 1000),
                summary=f"Read {rel_path} lines {eff_start}-{actual_end}/{total_lines}",
                structured={
                    "path": rel_path,
                    "content": sliced_text,
                    "start_line": eff_start,
                    "end_line": actual_end,
                    "total_lines": total_lines,
                    "truncated": is_truncated,
                    "next_start_line": next_start,
                },
                artifact_refs=artifact_refs,
            )

        if tool_name == "code_search":
            pattern_str = str(typed_input.get("pattern") or "")
            if not pattern_str:
                return ToolResult(
                    tool=tool_name,
                    status="error",
                    exit_code=2,
                    summary="code_search requires a non-empty 'pattern'",
                )
            subdir = str(typed_input.get("subdir") or ".")
            file_glob = str(typed_input.get("file_glob") or "").strip() or None
            raw_max = typed_input.get("max_results", 40)
            max_results = max(1, min(100, int(raw_max)))
            try:
                regex = re.compile(pattern_str)
            except re.error:
                regex = re.compile(re.escape(pattern_str))
            matches: list[dict[str, Any]] = []
            hit_limit = False
            for rel in self._workspace.list_files(subdir):
                if file_glob and not (
                    fnmatch.fnmatch(rel, file_glob) or fnmatch.fnmatch(os.path.basename(rel), file_glob)
                ):
                    continue
                try:
                    file_text = self._workspace.read_text(rel)
                except Exception:
                    continue
                for idx, line in enumerate(file_text.splitlines(), 1):
                    if regex.search(line):
                        matches.append({"file_path": rel, "line": idx, "text": line[:240]})
                        if len(matches) >= max_results:
                            hit_limit = True
                            break
                if hit_limit:
                    break
            return ToolResult(
                tool=tool_name,
                status="ok",
                duration_ms=int((time.monotonic() - start) * 1000),
                summary=f"Found {len(matches)} match(es) for {pattern_str!r}",
                structured={
                    "pattern": pattern_str,
                    "matches": matches,
                    "truncated": hit_limit,
                },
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

        if tool_name == "code_edit":
            rel_path = typed_input["path"]
            target = str(typed_input.get("target") or "")
            replacement = str(typed_input.get("replacement", ""))
            replace_all = bool(typed_input.get("replace_all", False))
            if not target:
                return ToolResult(
                    tool=tool_name,
                    status="error",
                    exit_code=2,
                    summary="code_edit requires non-empty 'target' text",
                )
            existing = self._workspace.read_text(rel_path)
            occurrences = existing.count(target)
            if occurrences == 0:
                return ToolResult(
                    tool=tool_name,
                    status="error",
                    exit_code=1,
                    summary=f"Target snippet not found in {rel_path!r}",
                )
            if occurrences > 1 and not replace_all:
                return ToolResult(
                    tool=tool_name,
                    status="error",
                    exit_code=1,
                    summary=f"Target snippet matched {occurrences} times in {rel_path!r}; pass replace_all=true or include more surrounding lines",
                )
            updated = existing.replace(target, replacement) if replace_all else existing.replace(target, replacement, 1)
            replaced_count = occurrences if replace_all else 1
            written = self._workspace.write_text(rel_path, updated)
            if self._artifacts is not None:
                artifact_refs.append(
                    self._artifacts.put_artifact(
                        task_id=context.task_id,
                        name=f"edit_{rel_path.replace('/', '_')}.txt",
                        content=updated,
                        summary=f"Edited {rel_path} ({replaced_count} replacement(s))",
                    )
                )
            return ToolResult(
                tool=tool_name,
                status="ok",
                duration_ms=int((time.monotonic() - start) * 1000),
                summary=f"Edited {rel_path} ({replaced_count} replacement(s))",
                structured={
                    "path": rel_path,
                    "replacements": replaced_count,
                    "resolved": str(written),
                },
                artifact_refs=artifact_refs,
            )

        return ToolResult(
            tool=tool_name,
            status="error",
            summary=f"Unknown tool {tool_name!r} for {self.provider_id()}",
        )

    def cancel(self, tool_call_id: str) -> CancelResult:
        return CancelResult(target_id=tool_call_id, cancelled=False, reason="synchronous fs tool")
