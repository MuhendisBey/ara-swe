"""Single-call compound graph discovery ToolProvider (IMP-GRA-02, ADR-011, ADR-016)."""

from __future__ import annotations

import json
import time
from typing import Any

from control_plane.domain.enums import AgentProfileName, Capability
from control_plane.domain.errors import WorkspaceSecurityError
from control_plane.domain.urns import ScopeLevel
from control_plane.memory.contracts import MemoryHit, MemoryQuery, MemoryType, ProviderHealth
from control_plane.retrieval.overlay_simulator import ScenarioDelta
from control_plane.retrieval.retrieval_api import RetrievalAPI, RetrievalRequest
from control_plane.runtimes.contracts import CancelResult
from control_plane.tools.contracts import ToolDefinition, ToolExecutionContext, ToolResult
from control_plane.tools.workspace import ExecutionWorkspace

_CODE_GRAPH_PROFILES = frozenset(
    {
        AgentProfileName.DEVELOPER,
        AgentProfileName.QA,
        AgentProfileName.REVIEWER,
        AgentProfileName.PLANNER,
        AgentProfileName.REPOSITORY_EXPLORER,
        AgentProfileName.TEST_EXPLORER,
        AgentProfileName.DEBUGGER,
    }
)

_KNOWLEDGE_TYPES = frozenset({MemoryType.RULE, MemoryType.LESSON, MemoryType.PROCEDURE})
_DEFAULT_ALLOWED_SCOPES = [
    ScopeLevel.L0_EXECUTION,
    ScopeLevel.L1_TEAM,
    ScopeLevel.L2_DOMAIN,
    ScopeLevel.L3_ORG,
]


def _utf8_json_bytes(payload: dict[str, Any]) -> int:
    return len(json.dumps(payload, sort_keys=True).encode("utf-8"))


def _compact_knowledge_items(hits: list[MemoryHit], *, limit: int = 5) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for hit in hits:
        if hit.entry.type not in _KNOWLEDGE_TYPES:
            continue
        summary = (hit.entry.summary or hit.entry.statement)[:180]
        items.append(
            {
                "memory_id": hit.entry.memory_id,
                "type": hit.entry.type.value,
                "summary": summary,
                "authority_level": hit.authority_level,
                "is_stale": hit.is_stale,
                "provenance_refs": list(hit.provenance_refs[:3]),
            }
        )
        if len(items) >= limit:
            break
    return items


class CodeGraphToolProvider:
    """Read-only compound Neo4j + live-workspace discovery tools (`graph_explore`, `graph_impact`)."""

    def __init__(
        self,
        retrieval_api: RetrievalAPI,
        workspace: ExecutionWorkspace,
        *,
        org: str = "default-org",
        repository: str | None = None,
        max_snippet_lines: int = 40,
        max_total_bytes: int = 3500,
    ) -> None:
        self._retrieval = retrieval_api
        self._workspace = workspace
        self._org = org
        self._repository = repository
        self._max_snippet_lines = max(1, int(max_snippet_lines))
        self._max_total_bytes = max(512, int(max_total_bytes))

    def provider_id(self) -> str:
        return "code_graph"

    def health(self) -> ProviderHealth:
        try:
            health = self._retrieval.health()
            return ProviderHealth(
                provider_id=self.provider_id(),
                healthy=bool(health.healthy),
                message=str(health.message),
            )
        except Exception as exc:  # pragma: no cover - defensive health guard
            return ProviderHealth(
                provider_id=self.provider_id(),
                healthy=False,
                message=str(exc),
            )

    def capabilities(self) -> set[Capability]:
        return {Capability.CODE_READ}

    def tool_definitions(self, profile: AgentProfileName) -> list[ToolDefinition]:
        if profile not in _CODE_GRAPH_PROFILES:
            return []
        return [
            ToolDefinition(
                name="graph_explore",
                canonical_name="graph_explore",
                capability=Capability.CODE_READ,
                description=(
                    "Single-call graph discovery returning topology entities, directional dependencies/dependents, "
                    "affected tests, active validated Rule/Lesson/Procedure summaries, and live-disk snippets."
                ),
                requires_idempotency_key=False,
                mutating=False,
                self_bounded_output=True,
            ),
            ToolDefinition(
                name="graph_impact",
                canonical_name="graph_impact",
                capability=Capability.CODE_READ,
                description=(
                    "Run zero-mutation ephemeral what-if impact simulation over CALLS/DEPENDS_ON topology "
                    "returning SIMULATED_IMPACT items, affected tests, and active related rules."
                ),
                requires_idempotency_key=False,
                mutating=False,
                self_bounded_output=True,
            ),
        ]

    def execute(
        self,
        tool_name: str,
        typed_input: dict[str, Any],
        context: ToolExecutionContext,
    ) -> ToolResult:
        start = time.monotonic()
        if tool_name == "graph_explore":
            return self._execute_explore(typed_input, start)
        if tool_name == "graph_impact":
            return self._execute_impact(typed_input, start)
        return ToolResult(
            tool=tool_name,
            status="error",
            exit_code=2,
            duration_ms=int((time.monotonic() - start) * 1000),
            summary=f"Unknown code_graph tool: {tool_name!r}",
        )

    def cancel(self, tool_call_id: str) -> CancelResult:
        return CancelResult(cancelled=False, reason="read-only synchronous tool")

    def _validate_paths(self, paths: list[str]) -> list[str]:
        validated: list[str] = []
        for raw_path in paths:
            cleaned = str(raw_path).strip()
            if not cleaned:
                continue
            self._workspace.resolve_path(cleaned)
            validated.append(cleaned)
        return validated

    def _read_live_snippets(
        self,
        candidate_files: list[str],
        *,
        max_files: int = 3,
    ) -> list[dict[str, Any]]:
        snippets: list[dict[str, Any]] = []
        seen: set[str] = set()
        for rel_path in candidate_files:
            if rel_path in seen:
                continue
            seen.add(rel_path)
            try:
                resolved = self._workspace.resolve_path(rel_path)
                if not resolved.is_file():
                    continue
                text = self._workspace.read_text(rel_path)
            except (WorkspaceSecurityError, OSError, UnicodeDecodeError):
                continue
            lines = text.splitlines()
            total_lines = len(lines)
            slice_lines = lines[: self._max_snippet_lines]
            snippets.append(
                {
                    "path": rel_path,
                    "start_line": 1 if total_lines > 0 else 0,
                    "end_line": len(slice_lines),
                    "total_lines": total_lines,
                    "content": "\n".join(slice_lines),
                }
            )
            if len(snippets) >= max_files:
                break
        return snippets

    def _fit_byte_budget(self, payload: dict[str, Any]) -> dict[str, Any]:
        if _utf8_json_bytes(payload) <= self._max_total_bytes:
            return payload

        result = json.loads(json.dumps(payload))
        # 1. Trim snippet contents line by line, then drop trailing snippets
        snippets = result.get("snippets")
        if isinstance(snippets, list):
            for cap_lines in (20, 12, 6):
                if _utf8_json_bytes(result) <= self._max_total_bytes:
                    break
                for snip in snippets:
                    if isinstance(snip, dict) and isinstance(snip.get("content"), str):
                        lines = snip["content"].splitlines()
                        if len(lines) > cap_lines:
                            snip["content"] = "\n".join(lines[:cap_lines])
                            snip["end_line"] = cap_lines
            while snippets and _utf8_json_bytes(result) > self._max_total_bytes:
                last = snippets[-1]
                content = last.get("content", "") if isinstance(last, dict) else ""
                if isinstance(content, str) and len(content) > 120:
                    last["content"] = content[: len(content) // 2]
                    last["truncated"] = True
                else:
                    snippets.pop()

        # 2. Progressively cap list sections while preserving schema keys
        for cap in (8, 5, 3, 2, 1):
            if _utf8_json_bytes(result) <= self._max_total_bytes:
                break
            for key in (
                "dependents",
                "dependencies",
                "simulated_impacts",
                "affected_tests",
                "knowledge",
                "related_rules",
                "entities",
            ):
                items = result.get(key)
                if isinstance(items, list) and len(items) > cap:
                    result[key] = items[:cap]

        # 3. Last-resort truncation of string summaries inside remaining items
        if _utf8_json_bytes(result) > self._max_total_bytes:
            for key in ("knowledge", "related_rules"):
                for item in result.get(key, []):
                    if isinstance(item, dict) and isinstance(item.get("summary"), str):
                        item["summary"] = item["summary"][:80]
            for item in result.get("simulated_impacts", []):
                if isinstance(item, dict) and isinstance(item.get("via_path"), list):
                    item["via_path"] = item["via_path"][:3]

        while _utf8_json_bytes(result) > self._max_total_bytes:
            shrunk = False
            for key in (
                "snippets",
                "dependents",
                "dependencies",
                "simulated_impacts",
                "knowledge",
                "related_rules",
                "affected_tests",
                "entities",
            ):
                items = result.get(key)
                if isinstance(items, list) and items:
                    items.pop()
                    shrunk = True
                    break
            if not shrunk:
                break

        result["truncated"] = True
        return result

    def _execute_explore(self, typed_input: dict[str, Any], start: float) -> ToolResult:
        query = str(typed_input.get("query") or "").strip()
        raw_files = list(typed_input.get("files") or [])
        symbols = [str(s).strip() for s in (typed_input.get("symbols") or []) if str(s).strip()]
        include_snippets = bool(typed_input.get("include_snippets", True))

        try:
            files = self._validate_paths(raw_files)
        except WorkspaceSecurityError as exc:
            return ToolResult(
                tool="graph_explore",
                status="error",
                exit_code=1,
                duration_ms=int((time.monotonic() - start) * 1000),
                summary=f"Path validation rejected: {exc}",
            )

        effective_query = query or " ".join([*files[:4], *symbols[:4]]).strip() or "repository topology"
        try:
            retrieval_resp = self._retrieval.retrieve(
                RetrievalRequest(
                    query=MemoryQuery(
                        query_text=effective_query,
                        org=self._org,
                        repository=self._repository,
                        allowed_scopes=_DEFAULT_ALLOWED_SCOPES,
                        deny_unvalidated_lessons=True,
                        limit=5,
                    ),
                    file_paths=files,
                    symbols=symbols,
                )
            )
            seed_urns = [ent.urn for ent in retrieval_resp.resolved_entities]
            dependencies = (
                self._retrieval.find_dependencies(
                    seed_urns=seed_urns,
                    org=self._org,
                    repository=self._repository,
                    limit=12,
                )
                if seed_urns
                else []
            )
            dependents = (
                self._retrieval.find_dependents(
                    seed_urns=seed_urns,
                    org=self._org,
                    repository=self._repository,
                    limit=12,
                )
                if seed_urns
                else []
            )
            affected_tests = (
                self._retrieval.find_affected_tests(
                    seed_urns=seed_urns,
                    org=self._org,
                    repository=self._repository,
                    limit=12,
                )
                if seed_urns
                else []
            )
        except Exception as exc:
            return ToolResult(
                tool="graph_explore",
                status="error",
                exit_code=1,
                retryable=True,
                duration_ms=int((time.monotonic() - start) * 1000),
                summary=f"Code graph unavailable: {exc}",
            )

        entities = [
            {
                "urn": ent.urn,
                "label": ent.label,
                "name": ent.name,
                "file_path": ent.file_path,
                "symbol_name": ent.symbol_name,
            }
            for ent in retrieval_resp.resolved_entities[:10]
        ]
        dep_items = [d.model_dump(mode="json") for d in dependencies]
        caller_items = [d.model_dump(mode="json") for d in dependents]
        test_items = [t.model_dump(mode="json") for t in affected_tests]
        knowledge = _compact_knowledge_items(retrieval_resp.hits, limit=5)

        snippet_candidates = list(files)
        for ent in retrieval_resp.resolved_entities:
            if ent.file_path and ent.file_path not in snippet_candidates:
                snippet_candidates.append(ent.file_path)
        snippets = (
            self._read_live_snippets(snippet_candidates, max_files=3)
            if include_snippets
            else []
        )

        structured = self._fit_byte_budget(
            {
                "entities": entities,
                "dependencies": dep_items,
                "dependents": caller_items,
                "affected_tests": test_items,
                "knowledge": knowledge,
                "snippets": snippets,
            }
        )
        matched_urns = list(dict.fromkeys(ent.urn for ent in retrieval_resp.resolved_entities))
        return ToolResult(
            tool="graph_explore",
            status="ok",
            exit_code=0,
            duration_ms=int((time.monotonic() - start) * 1000),
            summary=(
                f"Explored {len(structured.get('entities', []))} entities, "
                f"{len(structured.get('dependents', []))} dependents, "
                f"{len(structured.get('affected_tests', []))} tests, "
                f"{len(structured.get('knowledge', []))} rules/lessons"
            ),
            structured=structured,
            target_entity_ids=matched_urns,
        )

    def _execute_impact(self, typed_input: dict[str, Any], start: float) -> ToolResult:
        raw_changed_files = list(typed_input.get("changed_files") or [])
        modified_symbols = [
            str(s).strip() for s in (typed_input.get("modified_symbols") or []) if str(s).strip()
        ]

        try:
            changed_files = self._validate_paths(raw_changed_files)
        except WorkspaceSecurityError as exc:
            return ToolResult(
                tool="graph_impact",
                status="error",
                exit_code=1,
                duration_ms=int((time.monotonic() - start) * 1000),
                summary=f"Path validation rejected: {exc}",
            )

        effective_query = (
            " ".join([*changed_files[:4], *modified_symbols[:4]]).strip() or "change impact analysis"
        )
        try:
            retrieval_resp = self._retrieval.retrieve(
                RetrievalRequest(
                    query=MemoryQuery(
                        query_text=effective_query,
                        org=self._org,
                        repository=self._repository,
                        changed_files=changed_files,
                        allowed_scopes=_DEFAULT_ALLOWED_SCOPES,
                        deny_unvalidated_lessons=True,
                        limit=5,
                    ),
                    file_paths=changed_files,
                    symbols=modified_symbols,
                    scenario_delta=ScenarioDelta(
                        changed_files=changed_files,
                        modified_symbols=modified_symbols,
                    ),
                )
            )
            seed_urns = [ent.urn for ent in retrieval_resp.resolved_entities]
            impact_urns = list(
                dict.fromkeys([*seed_urns, *(imp.urn for imp in retrieval_resp.simulated_impacts)])
            )
            affected_tests_raw = (
                self._retrieval.find_affected_tests(
                    seed_urns=impact_urns,
                    org=self._org,
                    repository=self._repository,
                    limit=15,
                )
                if impact_urns
                else []
            )
        except Exception as exc:
            return ToolResult(
                tool="graph_impact",
                status="error",
                exit_code=1,
                retryable=True,
                duration_ms=int((time.monotonic() - start) * 1000),
                summary=f"Code graph unavailable: {exc}",
            )

        simulated_items = [
            {
                "urn": imp.urn,
                "label": imp.label,
                "name": imp.name,
                "hop_distance": imp.hop_distance,
                "via_path": list(imp.via_path),
                "impact_tag": "SIMULATED_IMPACT",
            }
            for imp in retrieval_resp.simulated_impacts
        ]

        test_by_urn: dict[str, dict[str, Any]] = {
            t.urn: t.model_dump(mode="json") for t in affected_tests_raw
        }
        for imp in retrieval_resp.simulated_impacts:
            if imp.label == "Test" and imp.urn not in test_by_urn:
                test_by_urn[imp.urn] = {
                    "urn": imp.urn,
                    "name": imp.name,
                    "file_path": None,
                    "hop_distance": imp.hop_distance,
                }
        merged_tests = sorted(
            test_by_urn.values(),
            key=lambda item: (int(item.get("hop_distance") or 1), str(item.get("file_path") or item["name"])),
        )
        related_rules = _compact_knowledge_items(retrieval_resp.hits, limit=5)

        structured = self._fit_byte_budget(
            {
                "simulated_impacts": simulated_items,
                "affected_tests": merged_tests,
                "related_rules": related_rules,
            }
        )
        return ToolResult(
            tool="graph_impact",
            status="ok",
            exit_code=0,
            duration_ms=int((time.monotonic() - start) * 1000),
            summary=(
                f"Simulated {len(structured.get('simulated_impacts', []))} impact(s), "
                f"{len(structured.get('affected_tests', []))} affected test(s), "
                f"{len(structured.get('related_rules', []))} rule(s)"
            ),
            structured=structured,
            target_entity_ids=impact_urns,
        )
