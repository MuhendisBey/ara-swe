"""Allowlisted MinIO ArtifactReader ToolProvider for progressive disclosure & compacted log lookup (V1.2)."""

from __future__ import annotations

import time
from typing import Any

from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.domain.enums import AgentProfileName, Capability
from control_plane.memory.contracts import ProviderHealth
from control_plane.runtimes.contracts import CancelResult, ContextPack
from control_plane.tools.contracts import ToolDefinition, ToolExecutionContext, ToolResult

_MAX_ARTIFACT_LINES = 200
_MAX_ARTIFACT_CHARS = 16_000


class ArtifactReadToolProvider:
    """Read-only, ContextPack-allowlisted reader over MinIO artifacts (`read_artifact`)."""

    def __init__(self, artifact_store: MinioArtifactStore) -> None:
        self._artifacts = artifact_store
        self._allowed_uris: set[str] = set()
        self._uri_by_id: dict[str, str] = {}
        self._allowed_task_ids: set[str] = set()

    def provider_id(self) -> str:
        return "artifact_reader"

    def health(self) -> ProviderHealth:
        return ProviderHealth(provider_id=self.provider_id(), healthy=True)

    def capabilities(self) -> set[Capability]:
        return {Capability.CODE_READ}

    def tool_definitions(self, profile: AgentProfileName) -> list[ToolDefinition]:
        return [
            ToolDefinition(
                name="read_artifact",
                canonical_name="read_artifact",
                capability=Capability.CODE_READ,
                description=(
                    "Read up to 200 lines of an allowlisted MinIO s3:// artifact URI "
                    "(omit start_line/end_line or request wide 150-200 line blocks per call for SKILL.md or compacted logs)."
                ),
                mutating=False,
                self_bounded_output=True,
            )
        ]

    def allow_uris(self, uris: list[str] | set[str]) -> None:
        for u in uris:
            if isinstance(u, str) and u.startswith("s3://"):
                self._allowed_uris.add(u)

    def configure_from_context_pack(self, pack: ContextPack) -> None:
        self._allowed_task_ids.add(pack.task_id)
        for ref in pack.artifact_refs:
            self._allowed_uris.add(ref.uri)
            self._uri_by_id[ref.artifact_id] = ref.uri
        for hit in pack.retrieved_knowledge:
            for u in hit.provenance_refs:
                if u.startswith("s3://"):
                    self._allowed_uris.add(u)
            for ev in hit.entry.evidence_refs:
                if ev.uri.startswith("s3://"):
                    self._allowed_uris.add(ev.uri)
                    self._uri_by_id[ev.evidence_id] = ev.uri

    def _is_allowed(self, resolved_uri: str, task_id: str) -> bool:
        if resolved_uri in self._allowed_uris:
            return True
        allowed_prefixes = [f"s3://{self._artifacts.bucket}/tasks/{tid}/" for tid in (*self._allowed_task_ids, task_id)]
        return any(resolved_uri.startswith(pref) for pref in allowed_prefixes)

    def execute(
        self,
        tool_name: str,
        typed_input: dict[str, Any],
        context: ToolExecutionContext,
    ) -> ToolResult:
        if tool_name != "read_artifact":
            return ToolResult(
                tool=tool_name,
                status="error",
                summary=f"Unknown tool {tool_name!r} for {self.provider_id()}",
            )

        start = time.monotonic()
        raw_ref = str(typed_input.get("uri") or typed_input.get("artifact_id") or "").strip()
        if not raw_ref:
            return ToolResult(
                tool=tool_name,
                status="error",
                exit_code=2,
                summary="read_artifact requires a non-empty 'uri' or 'artifact_id'",
            )

        resolved_uri = self._uri_by_id.get(raw_ref, raw_ref)
        bucket_prefix = f"s3://{self._artifacts.bucket}/"
        if not resolved_uri.startswith(bucket_prefix):
            return ToolResult(
                tool=tool_name,
                status="denied",
                exit_code=1,
                summary=f"Denied artifact read outside active bucket: {raw_ref!r}",
            )
        if not self._is_allowed(resolved_uri, context.task_id):
            return ToolResult(
                tool=tool_name,
                status="denied",
                exit_code=1,
                summary=f"Denied artifact read for un-allowlisted URI: {resolved_uri!r}",
            )

        object_name = resolved_uri[len(bucket_prefix) :]
        try:
            resp = self._artifacts._client.get_object(self._artifacts.bucket, object_name)
            try:
                raw_bytes = resp.read()
            finally:
                resp.close()
                resp.release_conn()
        except Exception as exc:  # noqa: BLE001
            return ToolResult(
                tool=tool_name,
                status="error",
                exit_code=1,
                summary=f"Failed reading artifact {resolved_uri!r}: {exc}",
            )

        text = raw_bytes.decode("utf-8", errors="replace")
        lines = text.splitlines()
        total_lines = len(lines)
        raw_start = typed_input.get("start_line")
        raw_end = typed_input.get("end_line")
        eff_start = max(1, int(raw_start)) if raw_start is not None else 1

        if total_lines == 0:
            sliced = ""
            actual_end = 0
            truncated = False
            next_start = None
        else:
            eff_start = min(eff_start, total_lines)
            req_end = int(raw_end) if raw_end is not None else (eff_start + _MAX_ARTIFACT_LINES - 1)
            capped_end = min(total_lines, max(eff_start, min(req_end, eff_start + _MAX_ARTIFACT_LINES - 1)))
            win = lines[eff_start - 1 : capped_end]
            while len(win) > 1 and len("\n".join(win)) > _MAX_ARTIFACT_CHARS:
                win.pop()
            sliced = "\n".join(win)
            if len(sliced) > _MAX_ARTIFACT_CHARS:
                sliced = sliced[:_MAX_ARTIFACT_CHARS]
            actual_end = eff_start + len(win) - 1
            truncated = actual_end < total_lines or len(text) > len(sliced)
            next_start = actual_end + 1 if actual_end < total_lines else None

        return ToolResult(
            tool=tool_name,
            status="ok",
            duration_ms=int((time.monotonic() - start) * 1000),
            summary=f"Read artifact lines {eff_start}-{actual_end}/{total_lines}",
            structured={
                "uri": resolved_uri,
                "content": sliced,
                "start_line": eff_start,
                "end_line": actual_end,
                "total_lines": total_lines,
                "truncated": truncated,
                "next_start_line": next_start,
            },
        )

    def cancel(self, tool_call_id: str) -> CancelResult:
        return CancelResult(target_id=tool_call_id, cancelled=False, reason="synchronous artifact read")
