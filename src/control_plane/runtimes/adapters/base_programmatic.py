"""Programmatic external runtime adapter base supporting Warm/Cold/Cross-Runtime resume (ADR-005, ADR-007)."""

from __future__ import annotations

import time
from typing import Any

from ulid import ULID

from control_plane.domain.artifacts import ArtifactRef
from control_plane.domain.enums import (
    AgentProfileName,
    Capability,
    ResumeMode,
    RuntimeInvocationStatus,
    Verdict,
)
from control_plane.domain.errors import ControlPlaneError
from control_plane.domain.messages import FindingItem, InvocationBudget, QACheckResult
from control_plane.runtimes.contracts import (
    AgentResult,
    CancelResult,
    ContextPack,
    PortableCheckpoint,
    RuntimeCapabilities,
    RuntimeHealth,
)
from control_plane.runtimes.session_metadata import RuntimeSessionRegistry, SessionRecord
from control_plane.tools.contracts import ToolExecutionContext, ToolResult
from control_plane.tools.registry import ToolRegistry


class RuntimeMidTaskFailureError(ControlPlaneError):
    """Raised when an external runtime fails mid-task after persisting partial artifacts."""

    code = "RUNTIME_MID_TASK_FAILURE"

    def __init__(
        self,
        message: str,
        *,
        partial_artifacts: list[ArtifactRef] | None = None,
        partial_changed_files: list[str] | None = None,
        runtime_id: str = "external",
    ) -> None:
        super().__init__(message)
        self.partial_artifacts = list(partial_artifacts or [])
        self.partial_changed_files = list(partial_changed_files or [])
        self.runtime_id = runtime_id


class ProgrammaticAdapterBase:
    """Base programmatic adapter (never uses GUI IDE automation per ADR-005)."""

    def __init__(
        self,
        *,
        rt_id: str,
        tool_registry: ToolRegistry | None = None,
        session_registry: RuntimeSessionRegistry | None = None,
        healthy: bool = True,
        is_programmatic: bool = True,
        reason: str = "ok",
        native_capabilities: set[Capability] | None = None,
        ide_closed: bool = False,
        vendor_memory_available: bool = True,
        fail_mid_task: bool = False,
        simulate_compactions: int = 0,
        reported_context_tokens: int | None = None,
    ) -> None:
        self._rt_id = rt_id
        self._registry = tool_registry
        self._sessions = session_registry or RuntimeSessionRegistry()
        self._healthy = healthy
        self._is_programmatic = is_programmatic
        self._reason = reason
        self._native_caps = set(native_capabilities or set())
        self.ide_closed = ide_closed
        self.vendor_memory_available = vendor_memory_available
        self.fail_mid_task = fail_mid_task
        self.simulate_compactions = simulate_compactions
        self.reported_context_tokens = reported_context_tokens
        self.invocation_history: list[dict[str, Any]] = []

    def attach_tool_registry(self, tool_registry: ToolRegistry) -> None:
        self._registry = tool_registry

    @property
    def session_registry(self) -> RuntimeSessionRegistry:
        return self._sessions

    def runtime_id(self) -> str:
        return self._rt_id

    def health(self) -> RuntimeHealth:
        # S14 / A9: Programmatic runtimes stay healthy even if graphical IDE closes
        return RuntimeHealth(
            runtime_id=self._rt_id,
            healthy=self._healthy,
            is_programmatic=self._is_programmatic,
            reason=self._reason,
            details={
                "ide_closed": self.ide_closed,
                "vendor_memory_available": self.vendor_memory_available,
            },
        )

    def capabilities(self) -> RuntimeCapabilities:
        return RuntimeCapabilities(
            runtime_id=self._rt_id,
            capabilities=set(self._native_caps),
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
        return await self._run(
            profile=profile,
            context_pack=context_pack,
            budget=budget,
            resume_mode=ResumeMode.COLD,
            replayed_full_context=True,
        )

    async def resume(
        self,
        checkpoint: PortableCheckpoint,
        context_pack: ContextPack,
        budget: InvocationBudget,
        tools: list[Any] | None = None,
    ) -> AgentResult:
        target_profile = context_pack.target_profile or checkpoint.next_profile
        prev_session_id = context_pack.extra.get("resume_session_id")
        source_runtime_id = context_pack.extra.get("source_runtime_id")

        if (
            prev_session_id
            and source_runtime_id in {None, self._rt_id}
            and self._sessions.get(self._rt_id, str(prev_session_id)) is not None
        ):
            # M1: Warm resume reuses opaque session ID without full ContextPack replay
            return await self._run(
                profile=target_profile,
                context_pack=context_pack,
                budget=budget,
                resume_mode=ResumeMode.WARM,
                existing_session_id=str(prev_session_id),
                replayed_full_context=False,
            )

        mode = (
            ResumeMode.CROSS_RUNTIME
            if source_runtime_id and source_runtime_id != self._rt_id
            else ResumeMode.COLD
        )
        return await self._run(
            profile=target_profile,
            context_pack=context_pack,
            budget=budget,
            resume_mode=mode,
            replayed_full_context=True,
        )

    async def cancel(self, invocation_id: str) -> CancelResult:
        return CancelResult(target_id=invocation_id, cancelled=True, reason="cancelled programmatic invocation")

    async def _run(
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
        session_id = existing_session_id or f"{self._rt_id}-sess-{ULID()}"
        if existing_session_id is None:
            self._sessions.register(
                SessionRecord(
                    runtime_id=self._rt_id,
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
                "context_pack_tokens": context_pack.estimated_tokens,
            }
        )

        tool_results: list[ToolResult] = []
        artifact_refs: list[ArtifactRef] = []
        changed_files: list[str] = []
        commits: list[str] = []
        dev_tests: list[str] = []
        qa_checks: list[QACheckResult] = []
        findings: list[FindingItem] = []

        def _exec(name: str, payload: dict[str, Any], seq: int) -> ToolResult | None:
            if self._registry is None:
                return None
            ctx = ToolExecutionContext(
                task_id=context_pack.task_id,
                correlation_id=context_pack.correlation_id,
                actor_profile=profile,
                idempotency_key=f"{context_pack.task_id}:{invocation_id}:{seq}",
                workspace_branch=context_pack.branch_name,
            )
            tr = self._registry.execute(name, payload, ctx)
            tool_results.append(tr)
            artifact_refs.extend(tr.artifact_refs)
            return tr

        seq = 0
        if self.fail_mid_task:
            # Persist partial code edit / artifact before failing mid-task (S15 / A10)
            planned = dict(context_pack.extra.get("planned_edits", {}))
            if planned and self._registry is not None:
                first_path, first_content = next(iter(planned.items()))
                seq += 1
                tr = _exec("code_write", {"path": first_path, "content": first_content}, seq)
                if tr and tr.status == "ok":
                    changed_files.append(first_path)
            raise RuntimeMidTaskFailureError(
                f"Runtime {self._rt_id} crashed mid-task during {profile.value}",
                partial_artifacts=artifact_refs,
                partial_changed_files=changed_files,
                runtime_id=self._rt_id,
            )

        test_target = str(context_pack.extra.get("test_target") or "tests")
        if profile == AgentProfileName.DEVELOPER and self._registry is not None:
            for rel_path, content in dict(context_pack.extra.get("planned_edits", {})).items():
                seq += 1
                tr = _exec("code_write", {"path": rel_path, "content": content}, seq)
                if tr and tr.status == "ok":
                    changed_files.append(rel_path)
                    if rel_path.startswith("tests/") or "test_" in rel_path:
                        dev_tests.append(rel_path)
            seq += 1
            test_tr = _exec("run_unit_tests", {"target": test_target}, seq)
            verdict = Verdict.PASS if (test_tr and test_tr.status == "ok") else Verdict.FAIL
            if verdict == Verdict.PASS:
                seq += 1
                commit_tr = _exec(
                    "git_commit",
                    {"message": f"feat({context_pack.task_id}): {context_pack.objective[:50]}"},
                    seq,
                )
                if commit_tr and commit_tr.structured.get("commit_sha"):
                    commits.append(str(commit_tr.structured["commit_sha"]))
        elif profile == AgentProfileName.QA and self._registry is not None:
            seq += 1
            sa = _exec("run_static_analysis", {}, seq)
            seq += 1
            ut = _exec("run_unit_tests", {"target": test_target}, seq)
            sa_ok = bool(sa and sa.structured.get("passed", sa.status == "ok"))
            ut_ok = bool(ut and ut.structured.get("passed", ut.status == "ok"))
            qa_checks = [
                QACheckResult(check_name="static_analysis", verdict=Verdict.PASS if sa_ok else Verdict.FAIL, summary="static analysis"),
                QACheckResult(check_name="pytest", verdict=Verdict.PASS if ut_ok else Verdict.FAIL, summary="pytest"),
            ]
            verdict = Verdict.PASS if (sa_ok and ut_ok) else Verdict.FAIL
        elif profile == AgentProfileName.REVIEWER and self._registry is not None:
            seq += 1
            diff_tr = _exec("git_diff", {"base_ref": None}, seq)
            has_diff = bool(diff_tr and diff_tr.structured.get("has_changes"))
            forced = context_pack.extra.get("force_verdict")
            verdict = Verdict(str(forced).upper()) if forced else (Verdict.APPROVE if has_diff else Verdict.CHANGES_REQUESTED)
        else:
            verdict = Verdict.PASS

        duration_ms = int((time.monotonic() - start) * 1000)
        return AgentResult(
            invocation_id=invocation_id,
            runtime_id=self._rt_id,
            runtime_session_id=session_id,
            profile=profile,
            status=RuntimeInvocationStatus.COMPLETED,
            resume_mode_used=resume_mode,
            summary=f"{self._rt_id} completed {profile.value} ({resume_mode.value})",
            verdict=verdict,
            changed_files=changed_files,
            commits=commits,
            developer_tests=dev_tests,
            qa_checks=qa_checks,
            findings=findings,
            artifact_refs=artifact_refs,
            tokens_used=self.reported_context_tokens or 240,
            tool_calls_used=len(tool_results),
            duration_ms=duration_ms,
        )
