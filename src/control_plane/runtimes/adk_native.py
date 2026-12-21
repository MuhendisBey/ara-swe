"""ADK Native Reference Runtime built on Google ADK 2.15.1 (ADR-001, ADR-004)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from collections.abc import AsyncGenerator
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.models import BaseLlm, LlmRequest, LlmResponse
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.tools import FunctionTool
from google.genai import types
from pydantic import PrivateAttr
from ulid import ULID

from control_plane.config import load_profile_config
from control_plane.domain.artifacts import ArtifactRef
from control_plane.domain.enums import (
    AgentProfileName,
    ResumeMode,
    RuntimeInvocationStatus,
    Verdict,
)
from control_plane.domain.errors import PolicyViolationError, WorkspaceSecurityError
from control_plane.domain.messages import FindingItem, InvocationBudget, QACheckResult
from control_plane.memory.contracts import (
    EvidenceRef,
    MemoryCandidate,
    MemoryType,
    RepositoryValidity,
)
from control_plane.runtimes.contracts import (
    AgentResult,
    CancelResult,
    ContextPack,
    PortableCheckpoint,
    RuntimeCapabilities,
    RuntimeHealth,
)
from control_plane.runtimes.review_gates import evaluate_reviewer_criteria
from control_plane.runtimes.session_metadata import RuntimeSessionRegistry, SessionRecord
from control_plane.tools.contracts import ToolExecutionContext, ToolResult
from control_plane.tools.registry import ToolRegistry

_JSON_FENCE_RE = re.compile(r"^```(?:json)?\s*\n?(.*?)\n?```$", re.DOTALL | re.IGNORECASE)

_VERDICT_ALIASES: dict[str, Verdict] = {
    "APPROVE": Verdict.APPROVE,
    "APPROVED": Verdict.APPROVE,
    "PASS": Verdict.PASS,
    "PASSED": Verdict.PASS,
    "FAIL": Verdict.FAIL,
    "FAILED": Verdict.FAIL,
    "CHANGES_REQUESTED": Verdict.CHANGES_REQUESTED,
    "REJECT": Verdict.CHANGES_REQUESTED,
    "REJECTED": Verdict.CHANGES_REQUESTED,
    "PENDING": Verdict.PENDING,
}


def _strip_json_fences(text: str) -> str:
    stripped = text.strip()
    match = _JSON_FENCE_RE.match(stripped)
    if match:
        return match.group(1).strip()
    return stripped


def _parse_verdict(raw: Any) -> Verdict | None:
    if raw is None:
        return None
    normalized = str(raw).strip().upper()
    return _VERDICT_ALIASES.get(normalized)


def _compact_tool_response_payload(name: str, response: dict[str, Any]) -> dict[str, Any]:
    """Summarize large historical FunctionResponse payloads while preserving keys and artifact URIs."""
    structured = response.get("structured")
    src = structured if isinstance(structured, dict) else response
    compact: dict[str, Any] = {
        "_compacted_in_turn": True,
        "tool": name,
        "status": response.get("status", "ok"),
    }
    for key in (
        "exit_code",
        "http_status",
        "summary",
        "passed",
        "path",
        "uri",
        "commit_sha",
        "branch_name",
        "has_changes",
        "active_version",
        "start_line",
        "end_line",
        "total_lines",
        "truncated",
        "replacements",
    ):
        if key in response and response[key] is not None:
            compact[key] = response[key]
        elif isinstance(src, dict) and key in src and src[key] is not None:
            compact[key] = src[key]

    largest_text = ""
    for text_key in ("content", "stdout", "stderr", "diff", "output", "preview"):
        val = src.get(text_key) if isinstance(src, dict) else None
        if isinstance(val, str) and len(val) > len(largest_text):
            largest_text = val
    if largest_text:
        compact["head_excerpt"] = largest_text[:400]
        if len(largest_text) > 400:
            compact["tail_excerpt"] = largest_text[-600:]

    qg = src.get("quality_gates") if isinstance(src, dict) else None
    if isinstance(qg, dict) and isinstance(qg.get("violations"), list) and qg["violations"]:
        compact["quality_gates_violations"] = qg["violations"][:10]

    refs = response.get("artifact_refs")
    if isinstance(refs, list) and refs:
        compact["artifact_refs"] = [
            {
                "artifact_id": r.get("artifact_id"),
                "uri": r.get("uri"),
            }
            for r in refs[:4]
            if isinstance(r, dict)
        ]
    return compact


def compact_adk_llm_request(
    llm_request: LlmRequest,
    *,
    keep_recent_tool_responses: int = 4,
    char_threshold: int = 1500,
) -> int:
    """Sliding-window compaction over older FunctionResponse parts in LlmRequest (preserving id/name)."""
    contents = list(getattr(llm_request, "contents", None) or [])
    if not contents:
        return 0

    fr_positions: list[tuple[int, int]] = []
    for c_idx, content in enumerate(contents):
        parts = getattr(content, "parts", None) or []
        for p_idx, part in enumerate(parts):
            if getattr(part, "function_response", None) is not None:
                fr_positions.append((c_idx, p_idx))

    if len(fr_positions) <= keep_recent_tool_responses:
        return 0

    older_positions = set(fr_positions[:-keep_recent_tool_responses])
    compacted_count = 0
    updated_contents = list(contents)
    for c_idx, content in enumerate(contents):
        parts = list(getattr(content, "parts", None) or [])
        if not parts:
            continue
        changed_in_content = False
        new_parts = list(parts)
        for p_idx, part in enumerate(parts):
            if (c_idx, p_idx) not in older_positions:
                continue
            fr = getattr(part, "function_response", None)
            if fr is None or not isinstance(fr.response, dict):
                continue
            if fr.response.get("_compacted_in_turn"):
                continue
            serialized = json.dumps(fr.response, default=str)
            if len(serialized) <= char_threshold:
                continue
            compact_resp = _compact_tool_response_payload(fr.name or "tool", fr.response)
            new_parts[p_idx] = types.Part(
                function_response=types.FunctionResponse(
                    id=fr.id,
                    name=fr.name,
                    response=compact_resp,
                )
            )
            changed_in_content = True
            compacted_count += 1
        if changed_in_content:
            updated_contents[c_idx] = types.Content(role=content.role, parts=new_parts)

    if compacted_count > 0:
        llm_request.contents = updated_contents
    return compacted_count


def _build_role_instruction(
    profile: AgentProfileName,
    context_pack: ContextPack,
    test_target: str,
) -> str:
    base = (
        f"You are executing profile {profile.value} for task {context_pack.task_id}. "
        f"Objective: {context_pack.objective}. "
        f"Use only the provided workspace tools (unit test target: {test_target!r}). "
    )
    if profile == AgentProfileName.REVIEWER:
        return (
            base
            + "Prefer graph_explore / graph_impact once before broad list_files or repeated full-file code_read calls; use ranged code_read only for lines you plan to inspect in detail or edit. "
            + "You MUST run git_status and git_diff (and when reading changed files/tests with code_read, omit line bounds for files <= 300 lines or request wide 150-300 line blocks per call) before deciding. "
            + "Evaluate EVERY entry in acceptance_criteria individually with concrete file/test evidence. "
            + "You MUST return CHANGES_REQUESTED if any boundary or negative edge-case mentioned in acceptance_criteria lacks an explicit unit test. "
            + 'Respond ONLY with valid JSON (no prose outside JSON): '
            + '{"summary": "<concise review>", "verdict": "APPROVE" | "CHANGES_REQUESTED", '
            + '"criteria_results": [{"criterion": "<acceptance criterion>", "status": "PASS" | "FAIL", "evidence": "<file/test reference>"}], '
            + '"findings": [{"severity": "blocker|error|warning", "summary": "...", "file_path": "..."}]}.'
        )
    if profile == AgentProfileName.QA:
        return (
            base
            + "Prefer graph_explore / graph_impact once before broad list_files or repeated full-file code_read calls; use ranged code_read only for lines you plan to inspect in detail or edit. "
            + f'You MUST run run_static_analysis and run_unit_tests(target="{test_target}") before deciding. '
            + "Respond ONLY with valid JSON (no prose outside JSON): "
            + '{"summary": "<concise QA summary>", "verdict": "PASS" | "FAIL", '
            + '"findings": [{"severity": "error|warning", "summary": "...", "file_path": "..."}]}.'
        )
    if profile == AgentProfileName.DEVELOPER:
        retry_hint = (
            "RETRY MODE: Focus strictly on fixing `extra.retry_delta.unresolved_findings` in existing changed_files using code_edit/code_write, then build, test, and commit — do NOT re-read unrelated files. "
            if context_pack.extra.get("retry_delta")
            else ""
        )
        return (
            base
            + retry_hint
            + "Prefer graph_explore / graph_impact once before broad list_files or repeated full-file code_read calls; use ranged code_read only for lines you plan to inspect in detail or edit. "
            + "Honor retrieved_knowledge (including any active Procedure/Lesson rules and built-in config contracts; call read_artifact if an artifact URI or SKILL.md detail is needed). "
            + "Use code_read(path) without line bounds for files <= 300 lines or request wide 150-300 line blocks in a single call (avoid repeated small-chunk reads), code_search to locate symbols/usages without shell grep/sed loops, and code_edit for surgical edits (or code_write for new files). "
            + "Call install_dependencies if a dependencies manifest exists, "
            + f'run run_build and run_unit_tests(target="{test_target}") until all checks pass, and finish with git_commit on the task branch. '
            + 'Respond ONLY with valid JSON: {"summary": "<concise implementation summary>"}.'
        )
    if profile == AgentProfileName.DEPLOYMENT:
        action = str(context_pack.extra.get("deploy_action", "deploy"))
        env = str(context_pack.extra.get("environment", "staging"))
        version = str(context_pack.extra.get("artifact_version", "0.1.0-rc1"))
        return (
            base
            + f"Requested deploy_action={action!r}, environment={env!r}, artifact_version={version!r}. "
            + "Invoke the matching tool (deploy_release / verify_target_version / rollback_release) with those exact arguments. "
            + 'Respond ONLY with valid JSON: {"summary": "<concise deployment summary>"}.'
        )
    if profile == AgentProfileName.PLANNER:
        return (
            base
            + "Prefer graph_explore / graph_impact once before broad list_files or repeated full-file code_read calls; use ranged code_read only for lines you plan to inspect in detail or edit. "
            + "You have read-only workspace inspection tools (graph_explore, graph_impact, list_files, code_read, code_search; when calling code_read, omit line bounds or request wide 150-300 line blocks per call). Inspect existing_files if present. "
            + "1. Extract invariant architectural, security, compatibility, and coding-standard constraints into `extracted_rules`. "
            + "2. If the repository is greenfield or requests a multi-component system, decompose into 3 to 6 topologically ordered vertical slices (each <= 5 estimated_files, independently buildable & testable, zero overlapping estimated_files between parallel slices; include `.control-plane/quality_gates.yaml` in slice-1 when strict static/compatibility rules apply and `deploy/targets.yaml` when deployment targets are requested). "
            + "If the repository already exists and the prompt is a scoped follow-up feature/fix/packaging change, produce a single 1-slice plan. "
            + "3. Every slice MUST contain >= 2 concrete acceptance_criteria including explicit boundary/negative unit test requirements. "
            + "4. NEVER emit literal private LAN IPs or secrets — always preserve `${VAR}` placeholders listed in context. "
            + 'Respond ONLY with valid JSON (no prose outside JSON): '
            + '{"summary": "<concise plan summary>", "epic_id": "<slug>", "repo_name": "<repo>", '
            + '"detected_toolchain": "<python|typescript|null>", '
            + '"extracted_rules": [{"rule_id": "...", "summary": "...", "statement": "...", "scope": "L1_TEAM"}], '
            + '"slices": [{"slice_id": "slice-1", "title": "...", "objective": "...", '
            + '"acceptance_criteria": ["...", "..."], "dependencies": [], "estimated_files": ["..."], "toolchain": null}]}.'
        )
    if profile == AgentProfileName.PRODUCTION_VERIFIER:
        hc_url = str(context_pack.extra.get("healthcheck_url", "http://127.0.0.1:8080/healthz"))
        return (
            base
            + f"You MUST run http_healthcheck(endpoint={hc_url!r}), browser_check(url={hc_url!r}), and query_metrics(). "
            + 'Respond ONLY with valid JSON: {"summary": "<concise verification summary>"}.'
        )
    return base + 'Respond ONLY with valid JSON: {"summary": "<concise summary>"}.'


class DeterministicADKLlm(BaseLlm):
    """Deterministic BaseLlm driving real ADK LlmAgent -> FunctionTool execution loops."""

    model: str = "deterministic-adk-v1"
    _scripted_calls: list[tuple[str, dict[str, Any]]] = PrivateAttr(default_factory=list)
    _final_payload: dict[str, Any] = PrivateAttr(default_factory=dict)

    def __init__(
        self,
        *,
        scripted_calls: list[tuple[str, dict[str, Any]]],
        final_payload: dict[str, Any],
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._scripted_calls = list(scripted_calls)
        self._final_payload = dict(final_payload)

    async def generate_content_async(
        self,
        llm_request: LlmRequest,
        stream: bool = False,
    ) -> AsyncGenerator[LlmResponse, None]:
        completed_calls = sum(
            1
            for content in (llm_request.contents or [])
            for part in (content.parts or [])
            if part.function_response is not None
        )
        if completed_calls < len(self._scripted_calls):
            tool_name, args = self._scripted_calls[completed_calls]
            yield LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[types.Part.from_function_call(name=tool_name, args=args)],
                ),
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=120,
                    candidates_token_count=32,
                    total_token_count=152,
                ),
            )
            return

        yield LlmResponse(
            content=types.Content(
                role="model",
                parts=[types.Part.from_text(text=json.dumps(self._final_payload))],
            ),
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                prompt_token_count=140,
                candidates_token_count=48,
                total_token_count=188,
            ),
        )


class ADKNativeRuntime:
    """Mandatory Reference Runtime (ADR-004) executing via Google ADK Runner + FunctionTools."""

    def __init__(
        self,
        tool_registry: ToolRegistry,
        *,
        llm_mode: str | None = None,
        session_registry: RuntimeSessionRegistry | None = None,
        session_service: InMemorySessionService | None = None,
    ) -> None:
        self._registry = tool_registry
        self._llm_mode = llm_mode or os.getenv("CONTROL_PLANE_LLM_MODE", "deterministic")
        self._session_service = session_service or InMemorySessionService()
        self._sessions = session_registry or RuntimeSessionRegistry()
        self._cancelled: set[str] = set()
        self.invocation_history: list[dict[str, Any]] = []

    @property
    def session_registry(self) -> RuntimeSessionRegistry:
        return self._sessions

    @property
    def session_service(self) -> InMemorySessionService:
        return self._session_service

    def runtime_id(self) -> str:
        return "adk_native"

    def health(self) -> RuntimeHealth:
        return RuntimeHealth(
            runtime_id="adk_native",
            healthy=True,
            is_programmatic=True,
            reason="ok",
        )

    def capabilities(self) -> RuntimeCapabilities:
        return RuntimeCapabilities(
            runtime_id="adk_native",
            capabilities=set(),
            supports_warm_resume=True,
            supports_tool_injection=True,
        )

    async def invoke(
        self,
        profile: AgentProfileName,
        context_pack: ContextPack,
        budget: InvocationBudget,
        tools: list[Any] | None = None,
    ) -> AgentResult:
        return await self._execute_adk(
            profile=profile,
            context_pack=context_pack,
            budget=budget,
            resume_mode=ResumeMode.COLD,
        )

    async def resume(
        self,
        checkpoint: PortableCheckpoint,
        context_pack: ContextPack,
        budget: InvocationBudget,
        tools: list[Any] | None = None,
    ) -> AgentResult:
        target = context_pack.target_profile or checkpoint.next_profile
        prev_session_id = context_pack.extra.get("resume_session_id")
        source_runtime_id = context_pack.extra.get("source_runtime_id")

        if (
            prev_session_id
            and source_runtime_id in {None, "adk_native"}
            and self._sessions.get("adk_native", str(prev_session_id)) is not None
        ):
            return await self._execute_adk(
                profile=target,
                context_pack=context_pack,
                budget=budget,
                resume_mode=ResumeMode.WARM,
                existing_session_id=str(prev_session_id),
                replayed_full_context=False,
            )

        mode = (
            ResumeMode.CROSS_RUNTIME
            if source_runtime_id and source_runtime_id != "adk_native"
            else ResumeMode.COLD
        )
        return await self._execute_adk(
            profile=target,
            context_pack=context_pack,
            budget=budget,
            resume_mode=mode,
            replayed_full_context=True,
        )

    async def cancel(self, invocation_id: str) -> CancelResult:
        self._cancelled.add(invocation_id)
        return CancelResult(target_id=invocation_id, cancelled=True, reason="marked cancelled")

    async def _execute_adk(
        self,
        *,
        profile: AgentProfileName,
        context_pack: ContextPack,
        budget: InvocationBudget,
        resume_mode: ResumeMode,
        existing_session_id: str | None = None,
        replayed_full_context: bool = True,
    ) -> AgentResult:
        start = time.monotonic()
        invocation_id = f"inv-{ULID()}"
        session_id = existing_session_id or f"adk-sess-{ULID()}"
        if existing_session_id is None:
            self._sessions.register(
                SessionRecord(
                    runtime_id="adk_native",
                    session_id=session_id,
                    task_id=context_pack.task_id,
                    profile=profile.value,
                )
            )
        self.invocation_history.append(
            {
                "invocation_id": invocation_id,
                "session_id": session_id,
                "profile": profile.value,
                "resume_mode": resume_mode.value,
                "replayed_full_context": replayed_full_context,
            }
        )
        collected_results: list[ToolResult] = []
        collected_artifacts: list[ArtifactRef] = []
        tool_call_seq = 0

        artifact_reader = self._registry.get_provider("artifact_reader")
        if artifact_reader is not None and hasattr(artifact_reader, "configure_from_context_pack"):
            artifact_reader.configure_from_context_pack(context_pack)

        def _exec_tool(canonical_name: str, payload: dict[str, Any]) -> dict[str, Any]:
            nonlocal tool_call_seq
            tool_call_seq += 1
            if tool_call_seq > budget.max_tool_calls:
                return {"status": "error", "summary": "max_tool_calls budget exceeded"}
            ctx = ToolExecutionContext(
                task_id=context_pack.task_id,
                correlation_id=context_pack.correlation_id,
                actor_profile=profile,
                idempotency_key=f"{context_pack.task_id}:{invocation_id}:{tool_call_seq}",
                workspace_branch=context_pack.branch_name,
            )
            try:
                res = self._registry.execute(canonical_name, payload, ctx)
            except (
                WorkspaceSecurityError,
                PolicyViolationError,
                subprocess.TimeoutExpired,
                KeyError,
                ValueError,
            ) as exc:
                res = ToolResult(
                    tool=canonical_name,
                    status="error",
                    exit_code=1,
                    summary=f"{type(exc).__name__}: {exc}",
                )
            collected_results.append(res)
            collected_artifacts.extend(res.artifact_refs)
            if artifact_reader is not None and res.artifact_refs and hasattr(artifact_reader, "allow_uris"):
                artifact_reader.allow_uris([r.uri for r in res.artifact_refs])
            out = res.model_dump(mode="json")
            remaining = budget.max_tool_calls - tool_call_seq
            if budget.max_tool_calls >= 10 and 0 < remaining <= max(3, int(budget.max_tool_calls * 0.15)):
                out["_budget_warning"] = (
                    f"Only {remaining} tool calls remaining out of {budget.max_tool_calls}; "
                    "stop exploratory reads, run build/unit tests, and git_commit now."
                )
            return out

        adk_tools = self._build_adk_tools(profile, _exec_tool)
        scripted_calls, final_payload = self._plan_deterministic_actions(profile, context_pack)
        test_target = str(context_pack.extra.get("test_target") or "tests")
        is_live_llm = self._llm_mode == "gemini" and bool(os.getenv("GEMINI_API_KEY"))

        if is_live_llm:
            profile_cfg = load_profile_config(profile)
            model: str | BaseLlm = (
                os.getenv("CONTROL_PLANE_LLM_MODEL")
                or os.getenv("CONTROL_PLANE_GEMINI_MODEL")
                or profile_cfg.llm_model
            )
            resolved_model_name = str(model)
            model_escalated = bool(
                (os.getenv("CONTROL_PLANE_LLM_MODEL") or os.getenv("CONTROL_PLANE_GEMINI_MODEL"))
                and resolved_model_name != profile_cfg.llm_model
            )
        else:
            model = DeterministicADKLlm(
                scripted_calls=scripted_calls,
                final_payload=final_payload,
            )
            resolved_model_name = str(getattr(model, "model", "deterministic-adk-v1"))
            model_escalated = False

        role_instruction = _build_role_instruction(profile, context_pack, test_target)

        def _compact_before_model(_callback_context: Any, llm_request: LlmRequest) -> None:
            compact_adk_llm_request(llm_request)
            return None

        agent = LlmAgent(
            name=f"cp_{profile.value}_agent",
            description=f"Control Plane {profile.value} runtime agent",
            model=model,
            instruction=lambda _ctx, instr=role_instruction: instr,
            before_model_callback=_compact_before_model,
            tools=adk_tools,
        )
        runner = Runner(
            app_name="control_plane",
            agent=agent,
            session_service=self._session_service,
            auto_create_session=True,
        )

        tokens_used = 0
        final_text = ""
        if resume_mode == ResumeMode.WARM and not replayed_full_context:
            prompt_text = json.dumps(
                {
                    "task_id": context_pack.task_id,
                    "resume": "warm",
                    "session_id": session_id,
                    "unresolved_findings": [
                        f.model_dump(mode="json") for f in context_pack.unresolved_findings
                    ],
                }
            )
        else:
            prompt_text = json.dumps(
                {
                    "task_id": context_pack.task_id,
                    "profile": profile.value,
                    "objective": context_pack.objective,
                    "acceptance_criteria": context_pack.acceptance_criteria,
                    "branch_name": context_pack.branch_name,
                    "changed_files": context_pack.changed_files,
                    "modified_symbols": context_pack.modified_symbols,
                    "unresolved_findings": [
                        f.model_dump(mode="json") for f in context_pack.unresolved_findings
                    ],
                    "artifact_refs": [
                        {
                            "artifact_id": r.artifact_id,
                            "uri": r.uri,
                            "sha256": r.sha256,
                            "summary": r.summary,
                        }
                        for r in context_pack.artifact_refs
                    ],
                    "retrieved_knowledge": [
                        {
                            "memory_id": h.entry.memory_id,
                            "type": h.entry.type.value,
                            "summary": h.entry.summary,
                            "statement": h.entry.statement,
                            "provenance_refs": h.provenance_refs,
                            "is_stale": h.is_stale,
                            "authority_level": h.authority_level,
                        }
                        for h in context_pack.retrieved_knowledge
                    ],
                    "simulated_impact": context_pack.simulated_impact[:10],
                    "extra": {
                        k: v
                        for k, v in context_pack.extra.items()
                        if k
                        in {
                            "deploy_action",
                            "environment",
                            "artifact_version",
                            "healthcheck_url",
                            "test_target",
                            "existing_files",
                            "bound_placeholders",
                            "repo_name",
                            "epic_id",
                            "detected_toolchain",
                            "is_greenfield",
                            "retry_delta",
                        }
                    },
                }
            )
        async for event in runner.run_async(
            user_id="supervisor",
            session_id=session_id,
            new_message=types.Content(role="user", parts=[types.Part.from_text(text=prompt_text)]),
        ):
            if event.usage_metadata and event.usage_metadata.total_token_count:
                tokens_used += int(event.usage_metadata.total_token_count)
            if event.content and event.content.parts:
                for part in event.content.parts:
                    if part.text:
                        final_text = part.text

        duration_ms = int((time.monotonic() - start) * 1000)
        return self._synthesize_agent_result(
            invocation_id=invocation_id,
            session_id=session_id,
            profile=profile,
            resume_mode=resume_mode,
            context_pack=context_pack,
            tool_results=collected_results,
            artifact_refs=collected_artifacts,
            final_text=final_text,
            tokens_used=tokens_used,
            duration_ms=duration_ms,
            is_live_llm=is_live_llm,
            model_used=resolved_model_name,
            model_escalated=model_escalated,
        )

    def _build_adk_tools(
        self,
        profile: AgentProfileName,
        exec_fn: Any,
    ) -> list[FunctionTool]:
        resolved = self._registry.resolve_tools(profile)
        tools: list[FunctionTool] = []

        if "list_files" in resolved:
            def list_files(subdir: str = ".") -> dict[str, Any]:
                """List files inside the isolated ExecutionWorkspace."""
                return exec_fn("list_files", {"subdir": subdir})
            tools.append(FunctionTool(list_files))

        if "code_read" in resolved:
            def code_read(
                path: str,
                start_line: int | None = None,
                end_line: int | None = None,
            ) -> dict[str, Any]:
                """Read up to 300 lines of a file inside the isolated ExecutionWorkspace. Omit start_line/end_line to read lines 1-300 in one call, or request wide 150-300 line blocks per call (avoid repeated small-chunk reads)."""
                payload: dict[str, Any] = {"path": path}
                if start_line is not None:
                    payload["start_line"] = start_line
                if end_line is not None:
                    payload["end_line"] = end_line
                return exec_fn("code_read", payload)
            tools.append(FunctionTool(code_read))

        if "code_search" in resolved:
            def code_search(
                pattern: str,
                subdir: str = ".",
                file_glob: str = "",
                max_results: int = 40,
            ) -> dict[str, Any]:
                """Search files inside the workspace for a regex/text pattern without using shell."""
                payload: dict[str, Any] = {
                    "pattern": pattern,
                    "subdir": subdir,
                    "max_results": max_results,
                }
                if file_glob:
                    payload["file_glob"] = file_glob
                return exec_fn("code_search", payload)
            tools.append(FunctionTool(code_search))

        if "code_write" in resolved:
            def code_write(path: str, content: str) -> dict[str, Any]:
                """Write a file inside the isolated ExecutionWorkspace."""
                return exec_fn("code_write", {"path": path, "content": content})
            tools.append(FunctionTool(code_write))

        if "code_edit" in resolved:
            def code_edit(
                path: str,
                target: str,
                replacement: str,
                replace_all: bool = False,
            ) -> dict[str, Any]:
                """Surgically replace exact target text in an existing file inside ExecutionWorkspace."""
                return exec_fn(
                    "code_edit",
                    {
                        "path": path,
                        "target": target,
                        "replacement": replacement,
                        "replace_all": replace_all,
                    },
                )
            tools.append(FunctionTool(code_edit))

        if "read_artifact" in resolved:
            def read_artifact(
                uri: str,
                start_line: int | None = None,
                end_line: int | None = None,
            ) -> dict[str, Any]:
                """Read up to 200 lines from an allowlisted s3:// artifact URI (SKILL.md or offloaded logs). Omit start_line/end_line or request wide 150-200 line blocks per call."""
                payload: dict[str, Any] = {"uri": uri}
                if start_line is not None:
                    payload["start_line"] = start_line
                if end_line is not None:
                    payload["end_line"] = end_line
                return exec_fn("read_artifact", payload)
            tools.append(FunctionTool(read_artifact))

        if "install_dependencies" in resolved:
            def install_dependencies() -> dict[str, Any]:
                """Install workspace dependencies using the detected project toolchain."""
                return exec_fn("install_dependencies", {})
            tools.append(FunctionTool(install_dependencies))

        if "run_unit_tests" in resolved:
            def run_unit_tests(target: str = "tests") -> dict[str, Any]:
                """Run project unit tests inside the isolated ExecutionWorkspace."""
                return exec_fn("run_unit_tests", {"target": target})
            tools.append(FunctionTool(run_unit_tests))

        if "run_static_analysis" in resolved:
            def run_static_analysis() -> dict[str, Any]:
                """Run deterministic static analysis / lint inside the isolated ExecutionWorkspace."""
                return exec_fn("run_static_analysis", {})
            tools.append(FunctionTool(run_static_analysis))

        if "run_build" in resolved:
            def run_build() -> dict[str, Any]:
                """Verify project build/typecheck inside the isolated ExecutionWorkspace."""
                return exec_fn("run_build", {})
            tools.append(FunctionTool(run_build))

        if "run_shell" in resolved:
            def run_shell(command: str) -> dict[str, Any]:
                """Run a non-interactive policy-checked shell command in the workspace (prefer code_read/code_write for file edits)."""
                return exec_fn("run_shell", {"command": command})
            tools.append(FunctionTool(run_shell))

        if "git_status" in resolved:
            def git_status() -> dict[str, Any]:
                """Inspect git branch and HEAD commit."""
                return exec_fn("git_status", {})
            tools.append(FunctionTool(git_status))

        if "git_diff" in resolved:
            def git_diff(base_ref: str | None = None) -> dict[str, Any]:
                """Inspect git diff against base branch."""
                return exec_fn("git_diff", {"base_ref": base_ref})
            tools.append(FunctionTool(git_diff))

        if "git_commit" in resolved:
            def git_commit(message: str) -> dict[str, Any]:
                """Commit workspace changes to the isolated task branch."""
                return exec_fn("git_commit", {"message": message})
            tools.append(FunctionTool(git_commit))

        if "deploy_release" in resolved:
            def deploy_release(version: str, environment: str = "staging") -> dict[str, Any]:
                """Deploy artifact version to target environment."""
                return exec_fn("deploy_release", {"version": version, "environment": environment})
            tools.append(FunctionTool(deploy_release))

        if "verify_target_version" in resolved:
            def verify_target_version(environment: str = "staging") -> dict[str, Any]:
                """Verify active version running on target environment."""
                return exec_fn("verify_target_version", {"environment": environment})
            tools.append(FunctionTool(verify_target_version))

        if "rollback_release" in resolved:
            def rollback_release(target_version: str = "", environment: str = "staging") -> dict[str, Any]:
                """Rollback target environment to previous version."""
                payload: dict[str, Any] = {"environment": environment}
                if target_version:
                    payload["target_version"] = target_version
                return exec_fn("rollback_release", payload)
            tools.append(FunctionTool(rollback_release))

        if "http_healthcheck" in resolved:
            def http_healthcheck(endpoint: str = "http://127.0.0.1:8080/healthz") -> dict[str, Any]:
                """Run uncached HTTP smoke check."""
                return exec_fn("http_healthcheck", {"endpoint": endpoint})
            tools.append(FunctionTool(http_healthcheck))

        if "browser_check" in resolved:
            def browser_check(url: str = "http://127.0.0.1:8080/health") -> dict[str, Any]:
                """Run uncached Playwright browser check."""
                return exec_fn("browser_check", {"url": url})
            tools.append(FunctionTool(browser_check))

        if "query_metrics" in resolved:
            def query_metrics() -> dict[str, Any]:
                """Query post-deploy observability metrics."""
                return exec_fn("query_metrics", {})
            tools.append(FunctionTool(query_metrics))

        if "graph_explore" in resolved:
            def graph_explore(
                query: str = "",
                files: list[str] | None = None,
                symbols: list[str] | None = None,
                include_snippets: bool = True,
            ) -> dict[str, Any]:
                """Single-call compound graph discovery returning entities, dependencies, dependents, affected tests, active rules/lessons, and live-disk snippets."""
                return exec_fn(
                    "graph_explore",
                    {
                        "query": query,
                        "files": list(files or []),
                        "symbols": list(symbols or []),
                        "include_snippets": include_snippets,
                    },
                )
            tools.append(FunctionTool(graph_explore))

        if "graph_impact" in resolved:
            def graph_impact(
                changed_files: list[str] | None = None,
                modified_symbols: list[str] | None = None,
            ) -> dict[str, Any]:
                """Run zero-mutation ephemeral what-if impact simulation returning SIMULATED_IMPACT items, affected tests, and active related rules."""
                return exec_fn(
                    "graph_impact",
                    {
                        "changed_files": list(changed_files or []),
                        "modified_symbols": list(modified_symbols or []),
                    },
                )
            tools.append(FunctionTool(graph_impact))

        # Bind any dynamically discovered tools (e.g., McpToolProvider tools) cleanly to FunctionTool
        builtin_names = {
            "list_files",
            "code_read",
            "code_search",
            "code_write",
            "code_edit",
            "read_artifact",
            "install_dependencies",
            "run_unit_tests",
            "run_static_analysis",
            "run_build",
            "run_shell",
            "git_status",
            "git_diff",
            "git_commit",
            "deploy_release",
            "verify_target_version",
            "rollback_release",
            "http_healthcheck",
            "browser_check",
            "query_metrics",
            "graph_explore",
            "graph_impact",
        }
        for dyn_name, reg_entry in resolved.items():
            if dyn_name in builtin_names:
                continue

            def _make_dyn_tool(tool_key: str, tool_desc: str) -> FunctionTool:
                def _invoke(payload_json: str = "{}") -> dict[str, Any]:
                    try:
                        parsed = json.loads(payload_json) if payload_json else {}
                        payload = parsed if isinstance(parsed, dict) else {"value": parsed}
                    except json.JSONDecodeError:
                        payload = {"input": payload_json}
                    return exec_fn(tool_key, payload)

                _invoke.__name__ = re.sub(r"[^a-zA-Z0-9_]", "_", tool_key)
                _invoke.__doc__ = tool_desc
                return FunctionTool(_invoke)

            tools.append(_make_dyn_tool(dyn_name, reg_entry.definition.description))

        return tools

    @staticmethod
    def _plan_deterministic_actions(
        profile: AgentProfileName,
        context_pack: ContextPack,
    ) -> tuple[list[tuple[str, dict[str, Any]]], dict[str, Any]]:
        test_target = str(context_pack.extra.get("test_target") or "tests")
        if profile == AgentProfileName.DEVELOPER:
            calls: list[tuple[str, dict[str, Any]]] = [("list_files", {"subdir": "."})]
            planned_edits: dict[str, str] = dict(context_pack.extra.get("planned_edits", {}))
            for rel_path, content in planned_edits.items():
                calls.append(("code_write", {"path": rel_path, "content": content}))
            if context_pack.extra.get("install_dependencies"):
                calls.append(("install_dependencies", {}))
            calls.append(("run_build", {}))
            calls.append(("run_unit_tests", {"target": test_target}))
            calls.append(("git_commit", {"message": f"feat({context_pack.task_id}): {context_pack.objective[:60]}"}))
            return calls, {"summary": "Developer implementation and unit tests completed"}

        if profile == AgentProfileName.QA:
            calls = [
                ("run_static_analysis", {}),
                ("run_unit_tests", {"target": test_target}),
            ]
            qa_payload: dict[str, Any] = {"summary": "QA independent validation completed"}
            if context_pack.extra.get("force_verdict"):
                qa_payload["verdict"] = str(context_pack.extra["force_verdict"])
            if context_pack.extra.get("force_findings"):
                qa_payload["findings"] = context_pack.extra["force_findings"]
            return calls, qa_payload

        if profile == AgentProfileName.REVIEWER:
            calls = [
                ("git_status", {}),
                ("git_diff", {"base_ref": None}),
            ]
            for rel in context_pack.changed_files[:3]:
                calls.append(("code_read", {"path": rel}))
            forced_verdict = context_pack.extra.get("force_verdict")
            forced_findings = context_pack.extra.get("force_findings", [])
            payload: dict[str, Any] = {"summary": "Reviewer verification completed"}
            if forced_verdict:
                payload["verdict"] = str(forced_verdict)
            if forced_findings:
                payload["findings"] = forced_findings
            return calls, payload

        if profile == AgentProfileName.DEPLOYMENT:
            action = context_pack.extra.get("deploy_action", "deploy")
            env = str(context_pack.extra.get("environment", "staging"))
            version = str(context_pack.extra.get("artifact_version", "0.1.0-rc1"))
            if action == "verify_version":
                return [("verify_target_version", {"environment": env})], {
                    "summary": f"Verified target version on {env}"
                }
            if action == "rollback":
                return [("rollback_release", {"environment": env})], {
                    "summary": f"Rolled back {env}"
                }
            return [("deploy_release", {"version": version, "environment": env})], {
                "summary": f"Executed deploy of {version} to {env}"
            }

        if profile == AgentProfileName.PLANNER:
            forced_plan = context_pack.extra.get("forced_epic_plan")
            if isinstance(forced_plan, dict):
                return [("list_files", {"subdir": "."})], dict(forced_plan)
            repo_name = str(context_pack.extra.get("repo_name") or "target-repo")
            epic_id = str(context_pack.extra.get("epic_id") or f"epic-{repo_name}")
            detected_tc = context_pack.extra.get("detected_toolchain")
            is_greenfield = bool(context_pack.extra.get("is_greenfield", True))
            rules = [
                {
                    "rule_id": f"{epic_id}-rule-hygiene",
                    "summary": "Enforce boundary validation, zero secrets/private IPs, and deterministic tests",
                    "statement": (
                        "Never hardcode credentials or private RFC 1918 LAN IPs in tracked files; "
                        "use ${VAR} placeholders and cover boundary/negative cases with unit tests."
                    ),
                    "scope": "L1_TEAM",
                }
            ]
            if is_greenfield:
                slices = [
                    {
                        "slice_id": "slice-1",
                        "title": "Bootstrap core package & contracts",
                        "objective": f"Implement foundation contracts for {context_pack.objective[:160]}",
                        "acceptance_criteria": [
                            "Core module builds cleanly with typed contracts",
                            "Unit tests verify valid inputs and boundary/negative rejection cases",
                        ],
                        "dependencies": [],
                        "estimated_files": ["src/core.py", "tests/test_core.py"],
                        "toolchain": detected_tc,
                    },
                    {
                        "slice_id": "slice-2",
                        "title": "Implement primary workflow handler",
                        "objective": "Add workflow state & command handling built on slice-1 contracts",
                        "acceptance_criteria": [
                            "Handler integrates cleanly with core contracts",
                            "Unit tests cover invalid state transitions and empty-input boundaries",
                        ],
                        "dependencies": ["slice-1"],
                        "estimated_files": ["src/service.py", "tests/test_service.py"],
                        "toolchain": detected_tc,
                    },
                    {
                        "slice_id": "slice-3",
                        "title": "Add CLI/adapter integration & docs",
                        "objective": "Expose public entrypoint and runtime configuration",
                        "acceptance_criteria": [
                            "Entrypoint passes build, lint/static analysis, and full unit tests",
                            "Invalid argument and missing dependency paths fail closed in unit tests",
                        ],
                        "dependencies": ["slice-2"],
                        "estimated_files": ["src/cli.py", "tests/test_cli.py"],
                        "toolchain": detected_tc,
                    },
                ]
            else:
                slices = [
                    {
                        "slice_id": "slice-1",
                        "title": "Scoped follow-up change",
                        "objective": context_pack.objective[:300],
                        "acceptance_criteria": [
                            "Requested change integrates cleanly without breaking existing builds",
                            "Unit tests explicitly verify happy path and boundary/negative edge cases",
                        ],
                        "dependencies": [],
                        "estimated_files": ["src/followup.py", "tests/test_followup.py"],
                        "toolchain": detected_tc,
                    }
                ]
            return [("list_files", {"subdir": "."})], {
                "summary": f"Planned {len(slices)} vertical slice(s) for {repo_name}",
                "epic_id": epic_id,
                "repo_name": repo_name,
                "detected_toolchain": detected_tc,
                "extracted_rules": rules,
                "slices": slices,
            }

        if profile == AgentProfileName.PRODUCTION_VERIFIER:
            hc_url = str(context_pack.extra.get("healthcheck_url", "http://127.0.0.1:8080/healthz"))
            calls = [
                ("http_healthcheck", {"endpoint": hc_url}),
                ("browser_check", {"url": hc_url}),
                ("query_metrics", {}),
            ]
            return calls, {"summary": "Production verification completed"}

        return [("list_files", {"subdir": "."})], {"summary": f"Completed {profile.value}"}

    @staticmethod
    def _synthesize_agent_result(
        *,
        invocation_id: str,
        session_id: str,
        profile: AgentProfileName,
        resume_mode: ResumeMode,
        context_pack: ContextPack,
        tool_results: list[ToolResult],
        artifact_refs: list[ArtifactRef],
        final_text: str,
        tokens_used: int,
        duration_ms: int,
        is_live_llm: bool = False,
        model_used: str | None = None,
        model_escalated: bool = False,
    ) -> AgentResult:
        changed_files: list[str] = []
        commits: list[str] = []
        dev_tests: list[str] = []
        qa_checks: list[QACheckResult] = []
        findings: list[FindingItem] = []
        memory_candidates: list[MemoryCandidate] = []
        verdict = Verdict.PASS
        latest_test_passed: bool | None = None
        latest_build_passed: bool | None = None

        for tr in tool_results:
            if tr.tool in {"code_write", "code_edit"} and tr.status == "ok":
                path = tr.structured.get("path")
                if path:
                    if path not in changed_files:
                        changed_files.append(path)
                    if (
                        path.startswith(("tests/", "test/"))
                        or "test_" in path
                        or path.endswith((".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx"))
                    ) and path not in dev_tests:
                        dev_tests.append(path)
            elif tr.tool == "git_commit" and tr.status == "ok":
                sha = tr.structured.get("commit_sha")
                if sha:
                    commits.append(sha)
            elif tr.tool == "run_unit_tests":
                passed = bool(tr.structured.get("passed", tr.status == "ok"))
                latest_test_passed = passed
                qa_checks.append(
                    QACheckResult(
                        check_name="pytest",
                        verdict=Verdict.PASS if passed else Verdict.FAIL,
                        summary=tr.summary,
                        command=str(tr.structured.get("command") or "pytest tests -v"),
                        exit_code=tr.exit_code,
                        artifact_refs=tr.artifact_refs,
                    )
                )
                if not passed:
                    findings.append(
                        FindingItem(
                            finding_id=f"find-{ULID()}",
                            severity="error",
                            summary=f"Unit test failure: {tr.summary}",
                            evidence_artifact_ids=[r.artifact_id for r in tr.artifact_refs],
                        )
                    )
            elif tr.tool in {"run_static_analysis", "run_build"}:
                passed = bool(tr.structured.get("passed", tr.status == "ok"))
                if tr.tool == "run_build":
                    latest_build_passed = passed
                qa_checks.append(
                    QACheckResult(
                        check_name="static_analysis" if tr.tool == "run_static_analysis" else "run_build",
                        verdict=Verdict.PASS if passed else Verdict.FAIL,
                        summary=tr.summary,
                        exit_code=tr.exit_code,
                        artifact_refs=tr.artifact_refs,
                    )
                )
                if not passed:
                    verdict = Verdict.FAIL
                    findings.append(
                        FindingItem(
                            finding_id=f"find-{ULID()}",
                            severity="error",
                            summary=f"Static/build analysis failure ({tr.tool}): {tr.summary}",
                            evidence_artifact_ids=[r.artifact_id for r in tr.artifact_refs],
                        )
                    )
                    qg = tr.structured.get("quality_gates")
                    if isinstance(qg, dict):
                        for raw_v in qg.get("violations", []):
                            if isinstance(raw_v, dict):
                                file_path = raw_v.get("file_path")
                                line_no = raw_v.get("line")
                                loc = f"{file_path}:{line_no}" if file_path and line_no else (file_path or "<workspace>")
                                findings.append(
                                    FindingItem(
                                        finding_id=f"find-{ULID()}",
                                        severity=str(raw_v.get("severity", "error")),
                                        summary=f"[{raw_v.get('rule_id', 'quality_gate')}] {loc} — {raw_v.get('message', 'Quality gate violation')}",
                                        file_path=str(file_path) if file_path else None,
                                        line=int(line_no) if isinstance(line_no, int) else None,
                                        evidence_artifact_ids=[r.artifact_id for r in tr.artifact_refs],
                                    )
                                )
            elif tr.tool in {"http_healthcheck", "browser_check", "query_metrics"}:
                passed = bool(tr.structured.get("passed", tr.status == "ok"))
                qa_checks.append(
                    QACheckResult(
                        check_name=tr.tool,
                        verdict=Verdict.PASS if passed else Verdict.FAIL,
                        summary=tr.summary,
                        exit_code=tr.http_status,
                        artifact_refs=tr.artifact_refs,
                    )
                )
                if not passed:
                    verdict = Verdict.FAIL
                    findings.append(
                        FindingItem(
                            finding_id=f"find-{ULID()}",
                            severity="error",
                            summary=f"Verification failed ({tr.tool}): {tr.summary}",
                        )
                    )
            elif tr.tool == "deploy_release":
                deploy_res = str(tr.structured.get("result", "")).upper()
                if deploy_res == "UNKNOWN":
                    verdict = Verdict.PENDING
                elif deploy_res == "FAILED" or tr.status != "ok":
                    verdict = Verdict.FAIL
                    findings.append(
                        FindingItem(
                            finding_id=f"find-{ULID()}",
                            severity="error",
                            summary=tr.summary,
                        )
                    )
                else:
                    verdict = Verdict.PASS
            elif tr.tool == "verify_target_version":
                # Keep active_version accessible via findings/summary or structured check
                qa_checks.append(
                    QACheckResult(
                        check_name="verify_target_version",
                        verdict=Verdict.PASS if tr.status == "ok" else Verdict.FAIL,
                        summary=str(tr.structured.get("active_version", "")),
                    )
                )

        if latest_test_passed is False or (profile == AgentProfileName.DEVELOPER and latest_build_passed is False):
            verdict = Verdict.FAIL
        elif profile == AgentProfileName.DEVELOPER and latest_test_passed is True and latest_build_passed is True:
            # Final in-turn build & unit test succeeded after any intermediate iteration edits
            findings = []
            verdict = Verdict.PASS

        parsed_payload: dict[str, Any] = {}
        cleaned_text = _strip_json_fences(final_text)
        summary = cleaned_text or final_text
        try:
            parsed = json.loads(cleaned_text)
            if isinstance(parsed, dict):
                parsed_payload = parsed
                if "summary" in parsed:
                    summary = str(parsed["summary"])
        except json.JSONDecodeError:
            summary = final_text

        if profile == AgentProfileName.QA:
            if "verdict" in parsed_payload:
                parsed_qa_verdict = _parse_verdict(parsed_payload["verdict"])
                if parsed_qa_verdict is None:
                    verdict = Verdict.FAIL
                    findings.append(
                        FindingItem(
                            finding_id=f"find-{ULID()}",
                            severity="error",
                            summary=f"Unrecognized QA verdict: {parsed_payload['verdict']!r}",
                        )
                    )
                elif verdict != Verdict.FAIL:
                    verdict = parsed_qa_verdict
                for raw_f in parsed_payload.get("findings", []):
                    if isinstance(raw_f, dict):
                        findings.append(
                            FindingItem(
                                finding_id=str(raw_f.get("finding_id") or f"find-{ULID()}"),
                                severity=str(raw_f.get("severity", "error")),
                                summary=str(raw_f.get("summary", "QA detected regression")),
                                file_path=raw_f.get("file_path"),
                            )
                        )
            elif is_live_llm:
                verdict = Verdict.FAIL
                findings.append(
                    FindingItem(
                        finding_id=f"find-{ULID()}",
                        severity="error",
                        summary="Live LLM QA omitted structured verdict or returned invalid JSON",
                    )
                )
            if is_live_llm and not qa_checks and verdict == Verdict.PASS:
                verdict = Verdict.FAIL
                findings.append(
                    FindingItem(
                        finding_id=f"find-{ULID()}",
                        severity="error",
                        summary="Live LLM QA cannot PASS without executed check evidence",
                    )
                )
            if verdict == Verdict.PASS and artifact_refs:
                ev_refs = [EvidenceRef.from_artifact(ref) for ref in artifact_refs[:2]]
                commit_ref = commits[-1] if commits else (
                    context_pack.checkpoint.commits[-1]
                    if context_pack.checkpoint and context_pack.checkpoint.commits
                    else "HEAD"
                )
                memory_candidates.append(
                    MemoryCandidate(
                        candidate_id=f"qa-lesson-{context_pack.task_id}",
                        statement=f"Verified implementation for '{context_pack.objective}' passes pytest and static analysis",
                        summary=f"QA verified: {context_pack.objective[:80]}",
                        type=MemoryType.LESSON,
                        producer_profile=profile.value,
                        runtime_id="adk_native",
                        source_session_id=session_id,
                        task_id=context_pack.task_id,
                        evidence_refs=ev_refs,
                        repository_validity=RepositoryValidity(
                            repository=context_pack.repository_path.rsplit("/", 1)[-1],
                            branch=context_pack.branch_name or "main",
                            commit=commit_ref,
                            files=list(context_pack.changed_files),
                        ),
                        confidence=0.9,
                    )
                )

        if profile == AgentProfileName.REVIEWER:
            diff_res = next((tr for tr in tool_results if tr.tool == "git_diff"), None)
            status_res = next((tr for tr in tool_results if tr.tool == "git_status"), None)
            on_protected = (
                status_res is not None
                and status_res.structured.get("branch_name") in {"main", "master"}
            )
            has_diff = bool(diff_res and diff_res.structured.get("has_changes"))
            if on_protected:
                verdict = Verdict.CHANGES_REQUESTED
                findings.append(
                    FindingItem(
                        finding_id=f"find-{ULID()}",
                        severity="blocker",
                        summary="Changes must be isolated on agent/task branch, not main/master",
                    )
                )
            elif not has_diff:
                verdict = Verdict.CHANGES_REQUESTED
                findings.append(
                    FindingItem(
                        finding_id=f"find-{ULID()}",
                        severity="error",
                        summary="Empty git diff against base branch",
                    )
                )
            elif "verdict" in parsed_payload:
                parsed_rev_verdict = _parse_verdict(parsed_payload["verdict"])
                if parsed_rev_verdict == Verdict.APPROVE:
                    verdict = Verdict.APPROVE
                else:
                    verdict = Verdict.CHANGES_REQUESTED
                    if parsed_rev_verdict is None:
                        findings.append(
                            FindingItem(
                                finding_id=f"find-{ULID()}",
                                severity="error",
                                summary=f"Unrecognized Reviewer verdict: {parsed_payload['verdict']!r}",
                            )
                        )
                for raw_f in parsed_payload.get("findings", []):
                    if isinstance(raw_f, dict):
                        findings.append(
                            FindingItem(
                                finding_id=str(raw_f.get("finding_id") or f"find-{ULID()}"),
                                severity=str(raw_f.get("severity", "warning")),
                                summary=str(raw_f.get("summary", "Reviewer requested changes")),
                                file_path=raw_f.get("file_path"),
                            )
                        )
            elif is_live_llm:
                verdict = Verdict.CHANGES_REQUESTED
                findings.append(
                    FindingItem(
                        finding_id=f"find-{ULID()}",
                        severity="error",
                        summary="Live LLM Reviewer omitted structured verdict or returned invalid JSON",
                    )
                )
            else:
                verdict = Verdict.APPROVE

            if is_live_llm and not on_protected and has_diff and context_pack.acceptance_criteria:
                criteria_ok, criteria_findings = evaluate_reviewer_criteria(
                    context_pack.acceptance_criteria,
                    parsed_payload,
                )
                if not criteria_ok:
                    verdict = Verdict.CHANGES_REQUESTED
                    findings.extend(criteria_findings)

        return AgentResult(
            invocation_id=invocation_id,
            runtime_id="adk_native",
            runtime_session_id=session_id,
            profile=profile,
            status=RuntimeInvocationStatus.COMPLETED,
            resume_mode_used=resume_mode,
            summary=summary or f"{profile.value} completed",
            verdict=verdict,
            changed_files=changed_files,
            commits=commits,
            developer_tests=dev_tests,
            qa_checks=qa_checks,
            findings=findings,
            artifact_refs=artifact_refs,
            memory_candidates=memory_candidates,
            tokens_used=tokens_used,
            tool_calls_used=len(tool_results),
            duration_ms=duration_ms,
            model_used=model_used,
            model_escalated=model_escalated,
            structured_output=parsed_payload,
        )
