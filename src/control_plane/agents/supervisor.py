"""Supervisor single-writer orchestrator (ADR-002, ADR-003, ADR-011, ADR-014)."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from google.adk.sessions import InMemorySessionService
from ulid import ULID

from control_plane.agents.deployment import build_deployment_work_order
from control_plane.agents.developer import build_developer_work_order
from control_plane.agents.production_verifier import build_verifier_work_order
from control_plane.agents.qa import build_qa_work_order
from control_plane.agents.reviewer import build_reviewer_work_order
from control_plane.artifacts.manifest import merge_refs
from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.config import load_profile_config, load_runtime_policies
from control_plane.context.context_builder import ContextComposer
from control_plane.context.portable_checkpoint import build_portable_checkpoint
from control_plane.domain.bindings import LocalBindingManifest
from control_plane.domain.enums import (
    AgentProfileName,
    DeploymentResultStatus,
    MessageType,
    ResumeMode,
    RuntimeInvocationStatus,
    Verdict,
    WorkflowState,
)
from control_plane.domain.errors import BudgetExceededError, DelegationViolationError
from control_plane.domain.messages import AgentMessage, InvocationBudget
from control_plane.domain.task_state import (
    ActiveInvocation,
    PlanStep,
    TaskBudgets,
    TaskDeployment,
    TaskExecution,
    TaskIdentity,
    TaskImplementation,
    TaskPlan,
    TaskQA,
    TaskRequest,
    TaskReview,
    TaskState,
)
from control_plane.domain.urns import ScopeLevel, build_urn
from control_plane.memory.contracts import (
    MemoryEntry,
    MemoryProvenance,
    MemoryQuery,
    MemoryStatus,
)
from control_plane.memory.extractor import RuntimeMemoryExtractor
from control_plane.memory.ingestion_worker import KnowledgeIngestionWorker
from control_plane.memory.policy import MemoryPolicy
from control_plane.memory.providers.neo4j_graph import Neo4jMemoryProvider
from control_plane.memory.topology_sync import TopologySyncWorker
from control_plane.observability.events import make_event
from control_plane.observability.telemetry import record_agent_telemetry
from control_plane.orchestration.budgets import BudgetEnforcer
from control_plane.orchestration.delegation import DelegationGuard
from control_plane.orchestration.message_bus import InProcessMessageBus
from control_plane.orchestration.state_machine import WorkflowStateMachine
from control_plane.persistence.outbox import build_outbox_record
from control_plane.persistence.postgres_state import PostgresStateStore
from control_plane.retrieval.overlay_simulator import ScenarioDelta
from control_plane.retrieval.retrieval_api import RetrievalAPI, RetrievalRequest
from control_plane.runtimes.adapters.base_programmatic import RuntimeMidTaskFailureError
from control_plane.runtimes.adk_native import ADKNativeRuntime
from control_plane.runtimes.contracts import AgentResult, WorkerRuntime
from control_plane.runtimes.router import RuntimeRouter
from control_plane.runtimes.session_metadata import RuntimeSessionRegistry
from control_plane.tools.contracts import ToolProvider
from control_plane.tools.policy import Neo4jPolicyRule, ToolPolicyEngine
from control_plane.tools.providers.artifact_reader import ArtifactReadToolProvider
from control_plane.tools.providers.code_graph import CodeGraphToolProvider
from control_plane.tools.providers.declarative_deploy import DeclarativeDeployProvider
from control_plane.tools.providers.filesystem import FilesystemToolProvider
from control_plane.tools.providers.git_tools import GitToolProvider
from control_plane.tools.providers.shell_build_test import ShellBuildTestToolProvider
from control_plane.tools.registry import ToolRegistry
from control_plane.tools.workspace import LocalBranchWorkspace


class Supervisor:
    """Logical single writer of TaskState driving the engineering lifecycle (ADR-002)."""

    WRITER_ID = "supervisor"

    def __init__(
        self,
        *,
        pg_store: PostgresStateStore,
        neo4j_provider: Neo4jMemoryProvider,
        retrieval_api: RetrievalAPI,
        artifact_store: MinioArtifactStore,
        external_runtimes: dict[str, WorkerRuntime] | None = None,
        extra_tool_providers: list[ToolProvider] | None = None,
        neo4j_policies: list[Neo4jPolicyRule] | None = None,
        session_registry: RuntimeSessionRegistry | None = None,
        adk_session_service: InMemorySessionService | None = None,
        enable_declarative_deploy: bool = False,
        deploy_binding_manifest: LocalBindingManifest | dict[str, str] | None = None,
    ) -> None:
        self._pg = pg_store
        self._neo4j = neo4j_provider
        self._retrieval = retrieval_api
        self._artifacts = artifact_store
        self._external_runtimes = dict(external_runtimes or {})
        self._extra_tool_providers = list(extra_tool_providers or [])
        self._neo4j_policies = list(neo4j_policies or [])
        self._session_registry = session_registry or RuntimeSessionRegistry()
        self._adk_session_service = adk_session_service or InMemorySessionService()
        self._enable_declarative_deploy = enable_declarative_deploy
        self._deploy_binding_manifest = deploy_binding_manifest
        self._topology_sync = TopologySyncWorker(neo4j_provider)
        self._ingestion_worker = KnowledgeIngestionWorker(pg_store, neo4j_provider)
        self._composer = ContextComposer()
        self._extractor = RuntimeMemoryExtractor()
        self._memory_policy = MemoryPolicy()
        ceiling = load_runtime_policies().get("hard_ceiling", {})
        self._budget_enforcer = BudgetEnforcer(
            compaction_trigger_ratio=float(ceiling.get("compaction_trigger_ratio", 0.80)),
            child_spawn_budget_fraction=float(ceiling.get("child_spawn_budget_fraction", 0.35)),
        )
        self._delegation_guard = DelegationGuard(
            max_depth=int(ceiling.get("max_depth", 2)),
            max_children_per_parent=int(ceiling.get("max_children_per_parent", 3)),
            max_total_agents_per_task=int(ceiling.get("max_total_agents_per_task", 12)),
            max_review_fix_iterations=int(ceiling.get("max_review_fix_iterations", 3)),
            max_parallel_invocations=int(ceiling.get("max_parallel_invocations", 4)),
            max_concurrent_high_reasoning=int(ceiling.get("max_concurrent_high_reasoning", 2)),
            max_child_wall_time_seconds=int(ceiling.get("max_child_wall_time_seconds", 480)),
            max_tool_calls_per_child=int(ceiling.get("max_tool_calls_per_child", 25)),
            child_spawn_budget_fraction=float(ceiling.get("child_spawn_budget_fraction", 0.35)),
        )
        self._bus = InProcessMessageBus()
        self._specialist_cache: dict[tuple[str, str, str], AgentResult] = {}
        self._completed_specialists: dict[str, set[AgentProfileName]] = {}

    @property
    def message_bus(self) -> InProcessMessageBus:
        return self._bus

    @property
    def session_registry(self) -> RuntimeSessionRegistry:
        return self._session_registry

    @property
    def adk_session_service(self) -> InMemorySessionService:
        return self._adk_session_service

    def _build_runtime_infra(
        self,
        *,
        task_id: str,
        repo_path: str,
        base_branch: str,
        org: str = "default-org",
        repo_name: str | None = None,
        bootstrap_if_empty: bool = True,
        toolchain: str | None = None,
        extra_providers: list[ToolProvider] | None = None,
        denied_runtimes: set[str] | None = None,
        source_ref: str | None = None,
    ) -> tuple[LocalBranchWorkspace, ToolRegistry, dict[str, WorkerRuntime], RuntimeRouter]:
        tool_policy = ToolPolicyEngine()
        workspace = LocalBranchWorkspace(
            repo_path,
            task_id=task_id,
            base_branch=base_branch,
            forbidden_patterns=tool_policy.forbidden_command_patterns,
            protected_branches=tool_policy.protected_branches,
            bootstrap_if_empty=bootstrap_if_empty,
            start_point=source_ref,
        )
        registry = ToolRegistry(tool_policy, artifact_store=self._artifacts)
        registry.register_provider(FilesystemToolProvider(workspace, self._artifacts))
        if self._artifacts is not None:
            registry.register_provider(ArtifactReadToolProvider(self._artifacts))
        registry.register_provider(GitToolProvider(workspace, self._artifacts))
        registry.register_provider(
            ShellBuildTestToolProvider(
                workspace,
                self._artifacts,
                explicit_toolchain=toolchain,
            )
        )
        if self._retrieval is not None:
            registry.register_provider(
                CodeGraphToolProvider(
                    self._retrieval,
                    workspace,
                    org=org,
                    repository=repo_name,
                )
            )
        if self._enable_declarative_deploy or self._deploy_binding_manifest is not None:
            registry.register_provider(
                DeclarativeDeployProvider(
                    workspace,
                    binding_manifest=self._deploy_binding_manifest,
                    artifact_store=self._artifacts,
                )
            )
        for extra in self._extra_tool_providers + list(extra_providers or []):
            registry.register_provider(extra)

        for ext_rt in self._external_runtimes.values():
            if hasattr(ext_rt, "attach_tool_registry"):
                ext_rt.attach_tool_registry(registry)
            if hasattr(ext_rt, "_sessions"):
                ext_rt._sessions = self._session_registry

        runtimes: dict[str, WorkerRuntime] = {
            "adk_native": ADKNativeRuntime(
                registry,
                session_registry=self._session_registry,
                session_service=self._adk_session_service,
            ),
            **self._external_runtimes,
        }
        router = RuntimeRouter(
            runtimes=runtimes,
            tool_registry=registry,
            policy_engine=tool_policy,
            denied_runtimes=denied_runtimes,
        )
        return workspace, registry, runtimes, router

    async def run_to_approval(
        self,
        request: TaskRequest,
        *,
        task_id: str | None = None,
        planned_edits: dict[str, str] | None = None,
        iteration_edits: list[dict[str, str]] | None = None,
        qa_decisions: list[dict[str, Any]] | None = None,
        review_decisions: list[dict[str, Any]] | None = None,
        max_tokens: int | None = None,
        inherit_from_branch: str | None = None,
        skip_initial_developer: bool = False,
    ) -> TaskState:
        tid = task_id or f"task-{ULID()}"
        corr_id = f"corr-{ULID()}"
        repo_ref = request.repository_ref

        # 1. RECEIVED (v1)
        budgets = TaskBudgets(max_tokens=max_tokens) if max_tokens is not None else TaskBudgets()
        state = TaskState(
            identity=TaskIdentity(task_id=tid, correlation_id=corr_id, version=1),
            request=request,
            budgets=budgets,
        )
        evt_received = make_event(
            task_id=tid,
            correlation_id=corr_id,
            event_type="TASK_RECEIVED",
            actor=self.WRITER_ID,
            state_version=1,
            payload={"objective": request.objective},
        )
        state.audit.events.append(evt_received)
        self._pg.create_task(
            writer_id=self.WRITER_ID,
            initial_state=state,
            events=[evt_received],
        )

        # 2. Policy-hardened LocalBranchWorkspace (with greenfield bootstrap) + Topology Sync -> PLANNED (v2)
        workspace, _registry, runtimes, router = self._build_runtime_infra(
            task_id=tid,
            repo_path=repo_ref.repo_path,
            base_branch=repo_ref.base_branch,
            org=repo_ref.org,
            repo_name=repo_ref.repo_name,
            bootstrap_if_empty=repo_ref.bootstrap_if_empty,
            toolchain=repo_ref.toolchain,
            source_ref=inherit_from_branch,
        )
        ws_info = workspace.info()
        topo_summary = self._topology_sync.sync_repository(
            repo_ref.repo_path,
            org=repo_ref.org,
            domain=repo_ref.domain,
            team=repo_ref.team,
            repo_name=repo_ref.repo_name,
        )

        state = self._transition(
            state,
            target_state=WorkflowState.PLANNED,
            event_type="TASK_PLANNED",
            payload={
                "branch_name": ws_info.branch_name,
                "base_commit": ws_info.head_commit,
                "components_indexed": topo_summary.components,
            },
            mutate=lambda s: self._set_plan(s, ws_info.branch_name),
            checkpoint_next_profile=AgentProfileName.DEVELOPER,
            outbox_topic="task.planned",
        )

        # Bounded Developer -> QA -> Reviewer loop (S2, S3, S4)
        edits_queue = list(iteration_edits) if iteration_edits is not None else [planned_edits or {}]
        qa_queue = list(qa_decisions or [])
        review_queue = list(review_decisions or [])
        max_dev_attempts = self._delegation_guard.max_review_fix_iterations
        max_review_iters = self._delegation_guard.max_review_fix_iterations
        cycle_idx = 0

        try:
            while True:
                current_edits = edits_queue[min(cycle_idx, len(edits_queue) - 1)] if edits_queue else {}
                can_inherit_dev = (
                    cycle_idx == 0
                    and skip_initial_developer
                    and inherit_from_branch is not None
                    and bool(workspace.git_diff(base_ref=repo_ref.base_branch).strip())
                )

                if can_inherit_dev:
                    inherited_sha = workspace.info().head_commit
                    diff_files_proc = subprocess.run(
                        ["git", "diff", "--name-only", f"{repo_ref.base_branch}...HEAD"],
                        cwd=workspace.info().workspace_root,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    inherited_files = sorted(
                        ln.strip()
                        for ln in diff_files_proc.stdout.splitlines()
                        if ln.strip()
                    )
                    state = self._transition(
                        state,
                        target_state=WorkflowState.IMPLEMENTING,
                        event_type="DEVELOPER_INHERITED",
                        payload={"source_branch": inherit_from_branch},
                        mutate=lambda s: self._set_runtime_meta(
                            s, "supervisor", RuntimeInvocationStatus.ACTIVE
                        ),
                    )
                    state = self._transition(
                        state,
                        target_state=WorkflowState.IMPLEMENTED,
                        event_type="IMPLEMENTATION_INHERITED",
                        payload={
                            "source_branch": inherit_from_branch,
                            "changed_files": inherited_files,
                            "commits": [inherited_sha],
                        },
                        mutate=lambda s, files=inherited_files, sha=inherited_sha: (
                            setattr(s.implementation, "changed_files", files),
                            setattr(s.implementation, "commits", [sha]),
                            setattr(s.runtime_invocation, "status", RuntimeInvocationStatus.COMPLETED),
                        ),
                        checkpoint_next_profile=AgentProfileName.QA,
                    )
                    if not topo_summary.components:
                        topo_summary = self._topology_sync.sync_repository(
                            repo_ref.repo_path,
                            org=repo_ref.org,
                            domain=repo_ref.domain,
                            team=repo_ref.team,
                            repo_name=repo_ref.repo_name,
                        )
                    head_after_dev = inherited_sha
                else:
                    # --- Developer Phase ---
                    dev_profile_cfg = load_profile_config(AgentProfileName.DEVELOPER)
                    dev_route = router.select_runtime(dev_profile_cfg, neo4j_policies=self._neo4j_policies)
                    state = self._transition(
                        state,
                        target_state=WorkflowState.IMPLEMENTING,
                        event_type="DEVELOPER_DISPATCHED",
                        payload={
                            "runtime_id": dev_route.selected_runtime_id,
                            "attempt": cycle_idx + 1,
                            "provenance": {k.value: v for k, v in dev_route.capability_report.provenance.items()},
                        },
                        mutate=lambda s, r=dev_route: self._start_profile_attempt(
                            s, "developer", r.selected_runtime_id
                        ),
                    )

                    dev_retrieval = self._retrieval.retrieve(
                        RetrievalRequest(
                            query=MemoryQuery(
                                query_text=request.objective,
                                org=repo_ref.org,
                                repository=repo_ref.repo_name,
                                current_commit=workspace.info().head_commit,
                                allowed_scopes=[ScopeLevel.L0_EXECUTION, ScopeLevel.L1_TEAM],
                                deny_unvalidated_lessons=True,
                            )
                        )
                    )
                    dev_extra: dict[str, Any] = {"planned_edits": current_edits}
                    if "test_target" in request.metadata:
                        dev_extra["test_target"] = request.metadata["test_target"]
                    dev_pack = self._composer.compose(
                        task_state=state,
                        target_profile=AgentProfileName.DEVELOPER,
                        retrieval_response=dev_retrieval,
                        profile_config=dev_profile_cfg,
                        extra=dev_extra,
                    )
                    dev_msg_type = MessageType.FIX_RESPONSE if cycle_idx > 0 else MessageType.WORK_ORDER
                    dev_msg = build_developer_work_order(
                        state,
                        causation_id=state.audit.events[-1].event_id,
                        budget=InvocationBudget(
                            max_tokens=dev_profile_cfg.context_token_budget,
                            max_seconds=dev_profile_cfg.max_wall_time_seconds,
                            max_tool_calls=dev_profile_cfg.max_tool_calls,
                        ),
                    ).model_copy(update={"message_type": dev_msg_type})
                    self._bus.publish(dev_msg)

                    dev_rt = runtimes[dev_route.selected_runtime_id]
                    try:
                        dev_result = await dev_rt.invoke(
                            AgentProfileName.DEVELOPER,
                            dev_pack,
                            dev_msg.budget,
                        )
                    except RuntimeMidTaskFailureError as exc:
                        partial_artifacts = exc.partial_artifacts
                        partial_changed = exc.partial_changed_files
                        failed_rt_id = exc.runtime_id
                        failure_msg = str(exc)

                        # S15 / A10: Persist partial artifacts, checkpoint, and cross-runtime resume
                        def _apply_partial(
                            s: TaskState,
                            pa=partial_artifacts,
                            pc=partial_changed,
                        ) -> None:
                            s.artifacts.refs = merge_refs(s.artifacts.refs, pa)
                            s.implementation.changed_files = sorted(
                                set(s.implementation.changed_files) | set(pc)
                            )
                            s.runtime_invocation.status = RuntimeInvocationStatus.INTERRUPTED

                        state = self._transition(
                            state,
                            target_state=WorkflowState.IMPLEMENTING,
                            event_type="RUNTIME_INTERRUPTED",
                            payload={"failed_runtime": failed_rt_id, "reason": failure_msg},
                            mutate=_apply_partial,
                            checkpoint_next_profile=AgentProfileName.DEVELOPER,
                            allow_same_state=True,
                        )
                        ckpt = self._pg.get_latest_checkpoint(tid) or build_portable_checkpoint(
                            state, next_profile=AgentProfileName.DEVELOPER
                        )
                        _, _, recovery_runtimes, recovery_router = self._build_runtime_infra(
                            task_id=tid,
                            repo_path=repo_ref.repo_path,
                            base_branch=repo_ref.base_branch,
                            org=repo_ref.org,
                            repo_name=repo_ref.repo_name,
                            bootstrap_if_empty=repo_ref.bootstrap_if_empty,
                            toolchain=repo_ref.toolchain,
                            denied_runtimes={failed_rt_id},
                        )
                        fallback_route = recovery_router.select_runtime(
                            dev_profile_cfg, neo4j_policies=self._neo4j_policies
                        )
                        recovery_extra: dict[str, Any] = {
                            "planned_edits": current_edits,
                            "source_runtime_id": failed_rt_id,
                        }
                        if "test_target" in request.metadata:
                            recovery_extra["test_target"] = request.metadata["test_target"]
                        recovery_pack = self._composer.compose(
                            task_state=state,
                            target_profile=AgentProfileName.DEVELOPER,
                            retrieval_response=dev_retrieval,
                            profile_config=dev_profile_cfg,
                            checkpoint=ckpt,
                            extra=recovery_extra,
                        )
                        dev_rt = recovery_runtimes[fallback_route.selected_runtime_id]
                        dev_result = await dev_rt.resume(ckpt, recovery_pack, dev_msg.budget)
                        state.runtime_invocation.resume_mode = dev_result.resume_mode_used
                        state.runtime_invocation.runtime_id = dev_result.runtime_id

                    record_agent_telemetry(self._pg, tid, dev_result)
                    self._record_runtime_compaction_meta(state, dev_rt)
                    self._budget_enforcer.record_usage(
                        state,
                        tokens=dev_result.tokens_used,
                        tool_calls=dev_result.tool_calls_used,
                        wall_seconds=dev_result.duration_ms / 1000.0,
                    )

                    if dev_result.verdict == Verdict.FAIL:
                        if state.execution.attempt_counters.get("developer", 1) >= max_dev_attempts:
                            state = self._transition(
                                state,
                                target_state=WorkflowState.FAILED,
                                event_type="DEVELOPER_MAX_ATTEMPTS_EXCEEDED",
                                payload={
                                    "profile": dev_result.profile.value,
                                    "model_used": dev_result.model_used,
                                    "model_escalated": dev_result.model_escalated,
                                    "findings": [f.summary for f in dev_result.findings],
                                },
                                mutate=lambda s, dr=dev_result: self._apply_developer_result(s, dr),
                                outbox_topic="task.transitioned",
                            )
                            self._ingestion_worker.process_pending_batch()
                            return state
                        # S2: Remain in IMPLEMENTING and retry with test failure findings
                        state = self._transition(
                            state,
                            target_state=WorkflowState.IMPLEMENTING,
                            event_type="DEVELOPER_TESTS_FAILED",
                            payload={
                                "profile": dev_result.profile.value,
                                "model_used": dev_result.model_used,
                                "model_escalated": dev_result.model_escalated,
                                "findings": [f.summary for f in dev_result.findings],
                            },
                            mutate=lambda s, dr=dev_result: self._apply_developer_failure(s, dr),
                            checkpoint_next_profile=AgentProfileName.DEVELOPER,
                        )
                        cycle_idx += 1
                        continue

                    state = self._transition(
                        state,
                        target_state=WorkflowState.IMPLEMENTED,
                        event_type="TASK_IMPLEMENTED",
                        payload={
                            "profile": dev_result.profile.value,
                            "runtime_id": dev_result.runtime_id,
                            "model_used": dev_result.model_used,
                            "model_escalated": dev_result.model_escalated,
                            "changed_files": dev_result.changed_files,
                            "commits": dev_result.commits,
                        },
                        mutate=lambda s, dr=dev_result: self._apply_developer_result(s, dr),
                        checkpoint_next_profile=AgentProfileName.QA,
                    )

                    # For greenfield repos starting with zero indexed components, sync newly created files into Neo4j
                    if not topo_summary.components and dev_result.commits:
                        topo_summary = self._topology_sync.sync_repository(
                            repo_ref.repo_path,
                            org=repo_ref.org,
                            domain=repo_ref.domain,
                            team=repo_ref.team,
                            repo_name=repo_ref.repo_name,
                        )
                    head_after_dev = dev_result.commits[-1] if dev_result.commits else workspace.info().head_commit

                # --- QA Phase ---
                qa_profile_cfg = load_profile_config(AgentProfileName.QA)
                qa_route = router.select_runtime(qa_profile_cfg, neo4j_policies=self._neo4j_policies)
                state = self._transition(
                    state,
                    target_state=WorkflowState.QA_VALIDATING,
                    event_type="QA_DISPATCHED",
                    payload={"runtime_id": qa_route.selected_runtime_id},
                    mutate=lambda s, qr=qa_route: self._set_runtime_meta(
                        s, qr.selected_runtime_id, RuntimeInvocationStatus.ACTIVE
                    ),
                )
                qa_retrieval = self._retrieval.retrieve(
                    RetrievalRequest(
                        query=MemoryQuery(
                            query_text=f"QA verification {request.objective}",
                            org=repo_ref.org,
                            repository=repo_ref.repo_name,
                            current_commit=head_after_dev,
                            changed_files=list(state.implementation.changed_files),
                            allowed_scopes=[ScopeLevel.L0_EXECUTION, ScopeLevel.L1_TEAM],
                            deny_unvalidated_lessons=True,
                        ),
                        file_paths=list(state.implementation.changed_files),
                        scenario_delta=ScenarioDelta(changed_files=list(state.implementation.changed_files)),
                    )
                )
                qa_extra: dict[str, Any] = {}
                if "test_target" in request.metadata:
                    qa_extra["test_target"] = request.metadata["test_target"]
                if qa_queue:
                    qa_extra.update(qa_queue[min(cycle_idx, len(qa_queue) - 1)])
                qa_pack = self._composer.compose(
                    task_state=state,
                    target_profile=AgentProfileName.QA,
                    retrieval_response=qa_retrieval,
                    profile_config=qa_profile_cfg,
                    extra=qa_extra,
                )
                qa_msg = build_qa_work_order(state, causation_id=state.audit.events[-1].event_id)
                self._bus.publish(qa_msg)

                qa_result = await runtimes[qa_route.selected_runtime_id].invoke(
                    AgentProfileName.QA,
                    qa_pack,
                    qa_msg.budget,
                )
                record_agent_telemetry(self._pg, tid, qa_result)
                self._budget_enforcer.record_usage(
                    state,
                    tokens=qa_result.tokens_used,
                    tool_calls=qa_result.tool_calls_used,
                    wall_seconds=qa_result.duration_ms / 1000.0,
                )

                qa_outbox = self._prepare_qa_memory_outbox(state, qa_result, head_after_dev)

                if qa_result.verdict != Verdict.PASS:
                    state = self._transition(
                        state,
                        target_state=WorkflowState.QA_FAILED,
                        event_type="QA_FAILED",
                        payload={
                            "profile": qa_result.profile.value,
                            "model_used": qa_result.model_used,
                            "model_escalated": qa_result.model_escalated,
                            "findings": [f.summary for f in qa_result.findings],
                        },
                        mutate=lambda s, qres=qa_result: self._apply_qa_result(
                            s, qres, increment_fail_counter=True
                        ),
                        extra_outbox=qa_outbox,
                        checkpoint_next_profile=AgentProfileName.DEVELOPER,
                    )
                    self._bus.publish(
                        AgentMessage(
                            message_id=f"msg-{ULID()}",
                            task_id=tid,
                            correlation_id=corr_id,
                            causation_id=state.audit.events[-1].event_id,
                            sender_profile=AgentProfileName.QA,
                            recipient_profile=AgentProfileName.DEVELOPER,
                            message_type=MessageType.FIX_REQUEST,
                            objective=f"Fix QA regression: {'; '.join(f.summary for f in qa_result.findings)}",
                            artifact_refs=list(qa_result.artifact_refs),
                            requested_action="address_qa_regression",
                            payload={"findings": [f.model_dump(mode="json") for f in qa_result.findings]},
                        )
                    )
                    qa_attempts = state.execution.attempt_counters.get("qa_fail", 1)
                    if cycle_idx + 1 >= max_dev_attempts or (
                        iteration_edits is None and planned_edits is not None and len(edits_queue) == 1
                    ):
                        # If only a single deterministic edit set was passed without fix edits, stop at QA_FAILED
                        if iteration_edits is None:
                            self._ingestion_worker.process_pending_batch()
                            return state
                        state = self._transition(
                            state,
                            target_state=WorkflowState.FAILED,
                            event_type="QA_MAX_RETRIES_EXCEEDED",
                            payload={"attempts": qa_attempts},
                            outbox_topic="task.transitioned",
                        )
                        self._ingestion_worker.process_pending_batch()
                        return state
                    cycle_idx += 1
                    continue

                state = self._transition(
                    state,
                    target_state=WorkflowState.REVIEWING,
                    event_type="QA_PASSED",
                    payload={
                        "profile": qa_result.profile.value,
                        "model_used": qa_result.model_used,
                        "model_escalated": qa_result.model_escalated,
                        "checks": [c.check_name for c in qa_result.qa_checks],
                    },
                    mutate=lambda s, qres=qa_result: self._apply_qa_result(s, qres),
                    extra_outbox=qa_outbox,
                    checkpoint_next_profile=AgentProfileName.REVIEWER,
                )

                # --- Reviewer Phase ---
                rev_profile_cfg = load_profile_config(AgentProfileName.REVIEWER)
                rev_route = router.select_runtime(rev_profile_cfg, neo4j_policies=self._neo4j_policies)
                state = self._transition(
                    state,
                    target_state=WorkflowState.REVIEWING,
                    event_type="REVIEWER_DISPATCHED",
                    payload={"runtime_id": rev_route.selected_runtime_id},
                    mutate=lambda s, rr=rev_route: self._set_runtime_meta(
                        s, rr.selected_runtime_id, RuntimeInvocationStatus.ACTIVE
                    ),
                )
                rev_retrieval = self._retrieval.retrieve(
                    RetrievalRequest(
                        query=MemoryQuery(
                            query_text=f"Code review {request.objective}",
                            org=repo_ref.org,
                            repository=repo_ref.repo_name,
                            current_commit=head_after_dev,
                            changed_files=list(state.implementation.changed_files),
                            allowed_scopes=[ScopeLevel.L0_EXECUTION, ScopeLevel.L1_TEAM],
                            deny_unvalidated_lessons=True,
                        ),
                        file_paths=list(state.implementation.changed_files),
                        scenario_delta=ScenarioDelta(changed_files=list(state.implementation.changed_files)),
                    )
                )
                rev_extra: dict[str, Any] = {}
                if "test_target" in request.metadata:
                    rev_extra["test_target"] = request.metadata["test_target"]
                if review_queue:
                    forced = review_queue[min(state.review.iteration, len(review_queue) - 1)]
                    rev_extra.update(forced)

                rev_pack = self._composer.compose(
                    task_state=state,
                    target_profile=AgentProfileName.REVIEWER,
                    retrieval_response=rev_retrieval,
                    profile_config=rev_profile_cfg,
                    extra=rev_extra,
                )
                rev_msg = build_reviewer_work_order(state, causation_id=state.audit.events[-1].event_id)
                self._bus.publish(rev_msg)

                rev_result = await runtimes[rev_route.selected_runtime_id].invoke(
                    AgentProfileName.REVIEWER,
                    rev_pack,
                    rev_msg.budget,
                )
                record_agent_telemetry(self._pg, tid, rev_result)
                self._budget_enforcer.record_usage(
                    state,
                    tokens=rev_result.tokens_used,
                    tool_calls=rev_result.tool_calls_used,
                    wall_seconds=rev_result.duration_ms / 1000.0,
                )

                if rev_result.verdict == Verdict.APPROVE:
                    state = self._transition(
                        state,
                        target_state=WorkflowState.APPROVED,
                        event_type="REVIEW_APPROVED",
                        payload={
                            "profile": rev_result.profile.value,
                            "model_used": rev_result.model_used,
                            "model_escalated": rev_result.model_escalated,
                            "decision": rev_result.verdict.value,
                            "summary": rev_result.summary,
                        },
                        mutate=lambda s, rres=rev_result: self._apply_review_result(s, rres),
                        checkpoint_next_profile=AgentProfileName.DEPLOYMENT,
                        outbox_topic="task.transitioned",
                    )
                    self._ingestion_worker.process_pending_batch()
                    return state

                # S4: CHANGES_REQUESTED -> IMPLEMENTING loop bounded by max_review_fix_iterations=3
                state = self._transition(
                    state,
                    target_state=WorkflowState.CHANGES_REQUESTED,
                    event_type="REVIEW_CHANGES_REQUESTED",
                    payload={
                        "profile": rev_result.profile.value,
                        "model_used": rev_result.model_used,
                        "model_escalated": rev_result.model_escalated,
                        "decision": rev_result.verdict.value,
                        "summary": rev_result.summary,
                    },
                    mutate=lambda s, rres=rev_result: self._apply_review_result(s, rres),
                    checkpoint_next_profile=AgentProfileName.DEVELOPER,
                )
                self._bus.publish(
                    AgentMessage(
                        message_id=f"msg-{ULID()}",
                        task_id=tid,
                        correlation_id=corr_id,
                        causation_id=state.audit.events[-1].event_id,
                        sender_profile=AgentProfileName.REVIEWER,
                        recipient_profile=AgentProfileName.DEVELOPER,
                        message_type=MessageType.REVIEW_FINDING,
                        objective=f"Address review findings: {rev_result.summary}",
                        artifact_refs=list(rev_result.artifact_refs),
                        requested_action="address_review_findings",
                        payload={"findings": [f.model_dump(mode="json") for f in rev_result.findings]},
                    )
                )
                if state.review.iteration >= max_review_iters:
                    state = self._transition(
                        state,
                        target_state=WorkflowState.FAILED,
                        event_type="REVIEW_ITERATION_LIMIT_REACHED",
                        payload={"iteration": state.review.iteration, "limit": max_review_iters},
                        outbox_topic="task.transitioned",
                    )
                    self._ingestion_worker.process_pending_batch()
                    return state
                cycle_idx += 1

        except BudgetExceededError as exc:
            state = self._transition(
                state,
                target_state=WorkflowState.FAILED,
                event_type="TASK_BUDGET_EXCEEDED",
                payload={"error": str(exc)},
                outbox_topic="task.transitioned",
            )
            self._ingestion_worker.process_pending_batch()
            return state

    async def spawn_specialist(
        self,
        task_id: str,
        *,
        parent_invocation_id: str,
        parent_profile: AgentProfileName,
        parent_depth: int,
        specialist_profile: AgentProfileName,
        objective: str,
        requested_tokens: int | None = None,
    ) -> AgentResult:
        """Bounded child specialist spawn with duplicate reuse (S6) and D06 policy audit."""
        state = self._pg.get_task(task_id)
        if state is None:
            raise ValueError(f"Task {task_id!r} not found")

        cache_key = (task_id, specialist_profile.value, objective)
        if cache_key in self._specialist_cache:
            cached = self._specialist_cache[cache_key]
            self._transition(
                state,
                target_state=state.execution.current_state,
                event_type="SPECIALIST_REUSED",
                payload={
                    "specialist_profile": specialist_profile.value,
                    "reused_invocation_id": cached.invocation_id,
                },
                allow_same_state=True,
            )
            return cached

        requested_depth = parent_depth + 1
        completed = self._completed_specialists.get(task_id, set())
        try:
            self._delegation_guard.validate_spawn(
                state,
                parent_invocation_id=parent_invocation_id,
                requested_depth=requested_depth,
                target_profile=specialist_profile,
                completed_specialists=completed,
                parent_profile=parent_profile,
            )
        except DelegationViolationError as exc:
            self._transition(
                state,
                target_state=state.execution.current_state,
                event_type="CHILD_SPAWN_REJECTED",
                payload={
                    "parent_profile": parent_profile.value,
                    "specialist_profile": specialist_profile.value,
                    "requested_depth": requested_depth,
                    "reason": str(exc),
                },
                allow_same_state=True,
            )
            raise

        tokens_cap, seconds_cap, tools_cap = self._delegation_guard.cap_child_budget(
            state,
            requested_tokens=requested_tokens,
        )
        repo_ref = state.request.repository_ref
        _ws, _reg, runtimes, router = self._build_runtime_infra(
            task_id=task_id,
            repo_path=repo_ref.repo_path,
            base_branch=repo_ref.base_branch,
            org=repo_ref.org,
            repo_name=repo_ref.repo_name,
            bootstrap_if_empty=repo_ref.bootstrap_if_empty,
            toolchain=repo_ref.toolchain,
        )
        spec_cfg = load_profile_config(specialist_profile)
        route = router.select_runtime(spec_cfg, neo4j_policies=self._neo4j_policies)
        child_inv_id = f"inv-{ULID()}"

        def _register_child(s: TaskState) -> None:
            s.budgets.child_count += 1
            s.execution.active_invocations.append(
                ActiveInvocation(
                    invocation_id=child_inv_id,
                    profile=specialist_profile,
                    runtime_id=route.selected_runtime_id,
                    parent_invocation_id=parent_invocation_id,
                    depth=requested_depth,
                )
            )

        state = self._transition(
            state,
            target_state=state.execution.current_state,
            event_type="SPECIALIST_DISPATCHED",
            payload={
                "specialist_profile": specialist_profile.value,
                "depth": requested_depth,
                "runtime_id": route.selected_runtime_id,
                "budget_tokens": tokens_cap,
            },
            mutate=_register_child,
            allow_same_state=True,
        )

        pack = self._composer.compose(
            task_state=state,
            target_profile=specialist_profile,
            profile_config=spec_cfg,
            extra={"specialist_objective": objective},
        )
        budget = InvocationBudget(
            max_tokens=tokens_cap,
            max_seconds=seconds_cap,
            max_tool_calls=tools_cap,
        )
        q_msg = AgentMessage(
            message_id=f"msg-{ULID()}",
            task_id=task_id,
            correlation_id=state.identity.correlation_id,
            causation_id=state.audit.events[-1].event_id,
            sender_profile=parent_profile,
            recipient_profile=specialist_profile,
            message_type=MessageType.SPECIALIST_QUESTION,
            objective=objective,
            requested_action="investigate",
            budget=budget,
        )
        self._bus.publish(q_msg)

        result = await runtimes[route.selected_runtime_id].invoke(
            specialist_profile,
            pack,
            budget,
        )
        record_agent_telemetry(self._pg, task_id, result)
        self._bus.publish(
            AgentMessage(
                message_id=f"msg-{ULID()}",
                task_id=task_id,
                correlation_id=state.identity.correlation_id,
                causation_id=q_msg.message_id,
                sender_profile=specialist_profile,
                recipient_profile=parent_profile,
                message_type=MessageType.SPECIALIST_ANSWER,
                objective=result.summary,
                artifact_refs=list(result.artifact_refs),
                requested_action="return_findings",
                budget=budget,
            )
        )

        def _complete_child(s: TaskState) -> None:
            s.execution.active_invocations = [
                inv for inv in s.execution.active_invocations if inv.invocation_id != child_inv_id
            ]
            self._budget_enforcer.record_usage(
                s,
                tokens=result.tokens_used,
                tool_calls=result.tool_calls_used,
                wall_seconds=result.duration_ms / 1000.0,
            )

        self._transition(
            state,
            target_state=state.execution.current_state,
            event_type="SPECIALIST_COMPLETED",
            payload={
                "specialist_profile": specialist_profile.value,
                "invocation_id": result.invocation_id,
            },
            mutate=_complete_child,
            allow_same_state=True,
        )
        self._specialist_cache[cache_key] = result
        self._completed_specialists.setdefault(task_id, set()).add(specialist_profile)
        return result

    async def run_full_lifecycle(
        self,
        request: TaskRequest,
        *,
        task_id: str | None = None,
        planned_edits: dict[str, str] | None = None,
        iteration_edits: list[dict[str, str]] | None = None,
        qa_decisions: list[dict[str, Any]] | None = None,
        review_decisions: list[dict[str, Any]] | None = None,
        max_tokens: int | None = None,
        artifact_version: str = "0.1.0-rc1",
        environment: str = "staging",
        auto_rollback: bool = True,
        inherit_from_branch: str | None = None,
        skip_initial_developer: bool = False,
    ) -> TaskState:
        """Run full lifecycle from RECEIVED through APPROVED, DEPLOYING, DEPLOYED, VERIFYING -> COMPLETED | ROLLBACK_REQUIRED | FAILED."""
        state = await self.run_to_approval(
            request,
            task_id=task_id,
            planned_edits=planned_edits,
            iteration_edits=iteration_edits,
            qa_decisions=qa_decisions,
            review_decisions=review_decisions,
            max_tokens=max_tokens,
            inherit_from_branch=inherit_from_branch,
            skip_initial_developer=skip_initial_developer,
        )
        if state.execution.current_state != WorkflowState.APPROVED:
            return state
        return await self.deploy_and_verify(
            state,
            artifact_version=artifact_version,
            environment=environment,
            auto_rollback=auto_rollback,
        )

    def _record_deploy_usage(self, state: TaskState, task_id: str, result: AgentResult) -> None:
        record_agent_telemetry(self._pg, task_id, result)
        state.budgets.tokens_used += result.tokens_used
        state.budgets.tool_calls += result.tool_calls_used
        state.budgets.wall_time_seconds = round(
            state.budgets.wall_time_seconds + (result.duration_ms / 1000.0), 4
        )

    async def deploy_and_verify(
        self,
        state: TaskState,
        *,
        artifact_version: str = "0.1.0-rc1",
        environment: str = "staging",
        auto_rollback: bool = True,
    ) -> TaskState:
        """Execute DEPLOYING -> DEPLOYED -> VERIFYING -> COMPLETED | ROLLBACK_REQUIRED | FAILED (uncached)."""
        tid = state.identity.task_id
        repo_ref = state.request.repository_ref
        _ws, _reg, runtimes, router = self._build_runtime_infra(
            task_id=tid,
            repo_path=repo_ref.repo_path,
            base_branch=repo_ref.base_branch,
            org=repo_ref.org,
            repo_name=repo_ref.repo_name,
            bootstrap_if_empty=repo_ref.bootstrap_if_empty,
            toolchain=repo_ref.toolchain,
        )

        # 1. APPROVED -> DEPLOYING
        dep_cfg = load_profile_config(AgentProfileName.DEPLOYMENT)
        dep_route = router.select_runtime(dep_cfg, neo4j_policies=self._neo4j_policies)
        state = self._transition(
            state,
            target_state=WorkflowState.DEPLOYING,
            event_type="DEPLOYMENT_DISPATCHED",
            payload={"runtime_id": dep_route.selected_runtime_id, "version": artifact_version, "environment": environment},
            mutate=lambda s: self._set_deploy_meta(s, dep_route.selected_runtime_id, artifact_version, environment),
        )
        dep_pack = self._composer.compose(
            task_state=state,
            target_profile=AgentProfileName.DEPLOYMENT,
            profile_config=dep_cfg,
            extra={"deploy_action": "deploy", "artifact_version": artifact_version, "environment": environment},
        )
        dep_msg = build_deployment_work_order(state, causation_id=state.audit.events[-1].event_id)
        self._bus.publish(dep_msg)
        dep_result = await runtimes[dep_route.selected_runtime_id].invoke(
            AgentProfileName.DEPLOYMENT,
            dep_pack,
            dep_msg.budget,
        )
        self._record_deploy_usage(state, tid, dep_result)

        deploy_artifacts = list(dep_result.artifact_refs)
        if dep_result.verdict == Verdict.PENDING:
            # S9: Ambiguous deployment status -> mark UNKNOWN & verify target version before retry
            state = self._transition(
                state,
                target_state=WorkflowState.DEPLOYING,
                event_type="DEPLOYMENT_STATUS_UNKNOWN",
                payload={
                    "version": artifact_version,
                    "environment": environment,
                    "profile": dep_result.profile.value,
                    "model_used": dep_result.model_used,
                    "model_escalated": dep_result.model_escalated,
                },
                mutate=lambda s, da=deploy_artifacts: self._apply_deploy_outcome(
                    s, DeploymentResultStatus.UNKNOWN, da
                ),
                checkpoint_next_profile=AgentProfileName.DEPLOYMENT,
            )
            verify_pack = self._composer.compose(
                task_state=state,
                target_profile=AgentProfileName.DEPLOYMENT,
                profile_config=dep_cfg,
                extra={"deploy_action": "verify_version", "artifact_version": artifact_version, "environment": environment},
            )
            verify_res = await runtimes[dep_route.selected_runtime_id].invoke(
                AgentProfileName.DEPLOYMENT,
                verify_pack,
                dep_msg.budget,
            )
            self._record_deploy_usage(state, tid, verify_res)
            deploy_artifacts.extend(verify_res.artifact_refs)
            detected_version = next(
                (c.summary for c in verify_res.qa_checks if c.check_name == "verify_target_version"),
                "",
            )
            if detected_version != artifact_version:
                # Retry deploy once after confirming target version was NOT updated
                retry_pack = self._composer.compose(
                    task_state=state,
                    target_profile=AgentProfileName.DEPLOYMENT,
                    profile_config=dep_cfg,
                    extra={"deploy_action": "deploy", "artifact_version": artifact_version, "environment": environment},
                )
                dep_result = await runtimes[dep_route.selected_runtime_id].invoke(
                    AgentProfileName.DEPLOYMENT,
                    retry_pack,
                    dep_msg.budget,
                )
                self._record_deploy_usage(state, tid, dep_result)
                deploy_artifacts.extend(dep_result.artifact_refs)
                if dep_result.verdict != Verdict.PASS:
                    state = self._transition(
                        state,
                        target_state=WorkflowState.FAILED,
                        event_type="DEPLOYMENT_FAILED",
                        payload={
                            "version": artifact_version,
                            "environment": environment,
                            "profile": dep_result.profile.value,
                            "model_used": dep_result.model_used,
                            "model_escalated": dep_result.model_escalated,
                        },
                        mutate=lambda s, da=deploy_artifacts: self._apply_deploy_outcome(
                            s, DeploymentResultStatus.FAILED, da
                        ),
                        outbox_topic="task.transitioned",
                    )
                    self._ingestion_worker.process_pending_batch()
                    return state
        elif dep_result.verdict == Verdict.FAIL:
            state = self._transition(
                state,
                target_state=WorkflowState.FAILED,
                event_type="DEPLOYMENT_FAILED",
                payload={
                    "version": artifact_version,
                    "environment": environment,
                    "profile": dep_result.profile.value,
                    "model_used": dep_result.model_used,
                    "model_escalated": dep_result.model_escalated,
                },
                mutate=lambda s, da=deploy_artifacts: self._apply_deploy_outcome(
                    s, DeploymentResultStatus.FAILED, da
                ),
                outbox_topic="task.transitioned",
            )
            self._ingestion_worker.process_pending_batch()
            return state

        state = self._transition(
            state,
            target_state=WorkflowState.DEPLOYED,
            event_type="TASK_DEPLOYED",
            payload={
                "version": artifact_version,
                "environment": environment,
                "profile": dep_result.profile.value,
                "model_used": dep_result.model_used,
                "model_escalated": dep_result.model_escalated,
            },
            mutate=lambda s, da=deploy_artifacts: self._apply_deploy_outcome(
                s, DeploymentResultStatus.SUCCEEDED, da
            ),
            checkpoint_next_profile=AgentProfileName.PRODUCTION_VERIFIER,
        )

        # 2. DEPLOYED -> VERIFYING
        ver_cfg = load_profile_config(AgentProfileName.PRODUCTION_VERIFIER)
        ver_route = router.select_runtime(ver_cfg, neo4j_policies=self._neo4j_policies)
        state = self._transition(
            state,
            target_state=WorkflowState.VERIFYING,
            event_type="VERIFICATION_DISPATCHED",
            payload={
                "runtime_id": ver_route.selected_runtime_id,
                "provenance": {k.value: v for k, v in ver_route.capability_report.provenance.items()},
            },
            mutate=lambda s: self._set_runtime_meta(
                s, ver_route.selected_runtime_id, RuntimeInvocationStatus.ACTIVE
            ),
        )
        ver_extra: dict[str, Any] = {}
        if "healthcheck_url" in state.request.metadata:
            ver_extra["healthcheck_url"] = state.request.metadata["healthcheck_url"]
        elif _ws.resolve_path("deploy/targets.yaml").is_file() and (
            self._enable_declarative_deploy or self._deploy_binding_manifest is not None
        ):
            decl = DeclarativeDeployProvider(
                _ws,
                binding_manifest=self._deploy_binding_manifest,
                artifact_store=self._artifacts,
            )
            try:
                resolved_hc = decl.resolve_healthcheck_url(environment)
            except Exception:
                resolved_hc = None
            if resolved_hc:
                ver_extra["healthcheck_url"] = resolved_hc
        ver_pack = self._composer.compose(
            task_state=state,
            target_profile=AgentProfileName.PRODUCTION_VERIFIER,
            profile_config=ver_cfg,
            extra=ver_extra,
        )
        ver_msg = build_verifier_work_order(state, causation_id=state.audit.events[-1].event_id)
        self._bus.publish(ver_msg)
        ver_result = await runtimes[ver_route.selected_runtime_id].invoke(
            AgentProfileName.PRODUCTION_VERIFIER,
            ver_pack,
            ver_msg.budget,
        )
        self._record_deploy_usage(state, tid, ver_result)

        if ver_result.verdict == Verdict.PASS:
            state = self._transition(
                state,
                target_state=WorkflowState.COMPLETED,
                event_type="TASK_COMPLETED",
                payload={
                    "checks": [c.check_name for c in ver_result.qa_checks],
                    "profile": ver_result.profile.value,
                    "model_used": ver_result.model_used,
                    "model_escalated": ver_result.model_escalated,
                },
                mutate=lambda s: self._apply_verification_result(s, ver_result),
                checkpoint_next_profile=None,
                outbox_topic="task.transitioned",
            )
            self._ingestion_worker.process_pending_batch()
            return state

        # S10: Production smoke failed -> ROLLBACK_REQUIRED (+ configured rollback)
        state = self._transition(
            state,
            target_state=WorkflowState.ROLLBACK_REQUIRED,
            event_type="PRODUCTION_VERIFICATION_FAILED",
            payload={
                "findings": [f.summary for f in ver_result.findings],
                "profile": ver_result.profile.value,
                "model_used": ver_result.model_used,
                "model_escalated": ver_result.model_escalated,
            },
            mutate=lambda s: self._apply_verification_result(s, ver_result),
            outbox_topic="task.transitioned",
        )
        if auto_rollback:
            rb_pack = self._composer.compose(
                task_state=state,
                target_profile=AgentProfileName.DEPLOYMENT,
                profile_config=dep_cfg,
                extra={"deploy_action": "rollback", "environment": environment},
            )
            rb_result = await runtimes[dep_route.selected_runtime_id].invoke(
                AgentProfileName.DEPLOYMENT,
                rb_pack,
                dep_msg.budget,
            )
            self._record_deploy_usage(state, tid, rb_result)
            state = self._transition(
                state,
                target_state=WorkflowState.ROLLBACK_REQUIRED,
                event_type="ROLLBACK_EXECUTED",
                payload={
                    "environment": environment,
                    "profile": rb_result.profile.value,
                    "model_used": rb_result.model_used,
                    "model_escalated": rb_result.model_escalated,
                },
                mutate=lambda s: setattr(s.deployment, "result", DeploymentResultStatus.ROLLED_BACK),
            )
        self._ingestion_worker.process_pending_batch()
        return state

    async def run_standalone_deploy(
        self,
        request: TaskRequest,
        *,
        task_id: str | None = None,
        artifact_version: str = "0.1.0",
        environment: str = "staging",
        auto_rollback: bool = True,
    ) -> TaskState:
        """Create an APPROVED release TaskState at HEAD and execute DEPLOYING -> DEPLOYED -> VERIFYING."""
        tid = task_id or f"deploy-{ULID()}"
        corr_id = f"corr-{ULID()}"
        repo_path = Path(request.repository_ref.repo_path).resolve()
        head_commits: list[str] = []
        if (repo_path / ".git").exists():
            proc = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=repo_path,
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                head_commits.append(proc.stdout.strip())

        state = TaskState(
            identity=TaskIdentity(task_id=tid, correlation_id=corr_id, version=1),
            request=request,
            execution=TaskExecution(current_state=WorkflowState.APPROVED),
            implementation=TaskImplementation(
                branch_name=f"agent/task-{tid}",
                commits=head_commits,
            ),
            qa=TaskQA(verdict=Verdict.PASS),
            review=TaskReview(decision=Verdict.APPROVE, iteration=1),
            deployment=TaskDeployment(artifact_version=artifact_version, environment=environment),
        )
        evt = make_event(
            task_id=tid,
            correlation_id=corr_id,
            event_type="RELEASE_TASK_APPROVED",
            actor=self.WRITER_ID,
            state_version=1,
            payload={
                "objective": request.objective,
                "environment": environment,
                "artifact_version": artifact_version,
                "standalone": True,
            },
        )
        state.audit.events.append(evt)
        self._pg.create_task(
            writer_id=self.WRITER_ID,
            initial_state=state,
            events=[evt],
        )
        try:
            return await self.deploy_and_verify(
                state,
                artifact_version=artifact_version,
                environment=environment,
                auto_rollback=auto_rollback,
            )
        finally:
            if (repo_path / ".git").exists():
                subprocess.run(
                    ["git", "checkout", request.repository_ref.base_branch],
                    cwd=repo_path,
                    capture_output=True,
                    text=True,
                    check=False,
                )

    def pause_task(
        self,
        task_id: str,
        *,
        next_profile: AgentProfileName | None = None,
    ) -> TaskState:
        """Pause an active task and persist a PortableCheckpoint in PostgreSQL (M1, M2)."""
        state = self._pg.get_task(task_id)
        if state is None:
            raise ValueError(f"Task {task_id!r} not found")
        target_profile = next_profile or self._default_next_profile(state.execution.current_state)
        return self._transition(
            state,
            target_state=state.execution.current_state,
            event_type="TASK_PAUSED",
            payload={"next_profile": target_profile.value if target_profile else None},
            mutate=lambda s: setattr(
                s.runtime_invocation, "status", RuntimeInvocationStatus.PAUSED
            ),
            checkpoint_next_profile=target_profile,
            allow_same_state=True,
        )

    async def resume_task(
        self,
        task_id: str,
        *,
        planned_edits: dict[str, str] | None = None,
        prefer_warm: bool = True,
        deploy: bool = False,
        artifact_version: str = "0.1.0-rc1",
    ) -> TaskState:
        """Resume a paused or crashed task via Warm, Cold, or Cross-Runtime resume (S8, M1-M3, M11)."""
        state = self._pg.get_task(task_id)
        if state is None:
            raise ValueError(f"Task {task_id!r} not found")
        repo_ref = state.request.repository_ref
        checkpoint = self._pg.get_latest_checkpoint(task_id) or build_portable_checkpoint(
            state, next_profile=self._default_next_profile(state.execution.current_state)
        )
        workspace, _reg, runtimes, router = self._build_runtime_infra(
            task_id=task_id,
            repo_path=repo_ref.repo_path,
            base_branch=repo_ref.base_branch,
            org=repo_ref.org,
            repo_name=repo_ref.repo_name,
            bootstrap_if_empty=repo_ref.bootstrap_if_empty,
            toolchain=repo_ref.toolchain,
        )
        prev_runtime_id = state.runtime_invocation.runtime_id
        prev_session_id = state.runtime_invocation.runtime_session_id if prefer_warm else None

        # Resume Developer if not yet implemented
        if state.execution.current_state in {
            WorkflowState.PLANNED,
            WorkflowState.IMPLEMENTING,
            WorkflowState.QA_FAILED,
            WorkflowState.CHANGES_REQUESTED,
        }:
            dev_cfg = load_profile_config(AgentProfileName.DEVELOPER)
            dev_route = router.select_runtime(dev_cfg, neo4j_policies=self._neo4j_policies)
            dev_extra_res: dict[str, Any] = {
                "planned_edits": planned_edits or {},
                "resume_session_id": prev_session_id,
                "source_runtime_id": prev_runtime_id,
            }
            if "test_target" in state.request.metadata:
                dev_extra_res["test_target"] = state.request.metadata["test_target"]
            dev_pack = self._composer.compose(
                task_state=state,
                target_profile=AgentProfileName.DEVELOPER,
                profile_config=dev_cfg,
                checkpoint=checkpoint,
                extra=dev_extra_res,
            )
            dev_budget = InvocationBudget(
                max_tokens=dev_cfg.context_token_budget,
                max_seconds=dev_cfg.max_wall_time_seconds,
                max_tool_calls=dev_cfg.max_tool_calls,
            )
            dev_res = await runtimes[dev_route.selected_runtime_id].resume(
                checkpoint, dev_pack, dev_budget
            )
            record_agent_telemetry(self._pg, task_id, dev_res)
            state = self._transition(
                state,
                target_state=WorkflowState.IMPLEMENTED,
                event_type="TASK_RESUMED_AND_IMPLEMENTED",
                payload={"resume_mode": dev_res.resume_mode_used.value, "runtime_id": dev_res.runtime_id},
                mutate=lambda s: self._apply_resumed_dev(s, dev_res),
                checkpoint_next_profile=AgentProfileName.QA,
            )

        # Resume / run QA if currently IMPLEMENTED or QA_VALIDATING
        if state.execution.current_state in {WorkflowState.IMPLEMENTED, WorkflowState.QA_VALIDATING}:
            checkpoint = self._pg.get_latest_checkpoint(task_id) or checkpoint
            qa_cfg = load_profile_config(AgentProfileName.QA)
            qa_route = router.select_runtime(qa_cfg, neo4j_policies=self._neo4j_policies)
            if state.execution.current_state == WorkflowState.IMPLEMENTED:
                state = self._transition(
                    state,
                    target_state=WorkflowState.QA_VALIDATING,
                    event_type="QA_DISPATCHED",
                    payload={"runtime_id": qa_route.selected_runtime_id},
                    mutate=lambda s: self._set_runtime_meta(
                        s, qa_route.selected_runtime_id, RuntimeInvocationStatus.ACTIVE
                    ),
                )
            qa_extra_res: dict[str, Any] = {
                "resume_session_id": prev_session_id if checkpoint.next_profile == AgentProfileName.QA else None,
                "source_runtime_id": prev_runtime_id if checkpoint.next_profile == AgentProfileName.QA else None,
            }
            if "test_target" in state.request.metadata:
                qa_extra_res["test_target"] = state.request.metadata["test_target"]
            qa_pack = self._composer.compose(
                task_state=state,
                target_profile=AgentProfileName.QA,
                profile_config=qa_cfg,
                checkpoint=checkpoint,
                extra=qa_extra_res,
            )
            qa_msg = build_qa_work_order(state, causation_id=state.audit.events[-1].event_id)
            qa_res = await runtimes[qa_route.selected_runtime_id].resume(
                checkpoint, qa_pack, qa_msg.budget
            )
            record_agent_telemetry(self._pg, task_id, qa_res)
            head_sha = workspace.info().head_commit
            qa_outbox = self._prepare_qa_memory_outbox(state, qa_res, head_sha)
            state = self._transition(
                state,
                target_state=WorkflowState.REVIEWING if qa_res.verdict == Verdict.PASS else WorkflowState.QA_FAILED,
                event_type="QA_PASSED" if qa_res.verdict == Verdict.PASS else "QA_FAILED",
                payload={"resume_mode": qa_res.resume_mode_used.value},
                mutate=lambda s: self._apply_resumed_qa(s, qa_res),
                extra_outbox=qa_outbox,
                checkpoint_next_profile=AgentProfileName.REVIEWER if qa_res.verdict == Verdict.PASS else AgentProfileName.DEVELOPER,
            )
            if state.execution.current_state != WorkflowState.REVIEWING:
                self._ingestion_worker.process_pending_batch()
                return state

        # Resume / run Reviewer if currently REVIEWING (S8: skips Dev + QA!)
        if state.execution.current_state == WorkflowState.REVIEWING:
            checkpoint = self._pg.get_latest_checkpoint(task_id) or checkpoint
            rev_cfg = load_profile_config(AgentProfileName.REVIEWER)
            rev_route = router.select_runtime(rev_cfg, neo4j_policies=self._neo4j_policies)
            rev_extra_res: dict[str, Any] = {
                "resume_session_id": prev_session_id if checkpoint.next_profile == AgentProfileName.REVIEWER else None,
                "source_runtime_id": prev_runtime_id if checkpoint.next_profile == AgentProfileName.REVIEWER else None,
            }
            if "test_target" in state.request.metadata:
                rev_extra_res["test_target"] = state.request.metadata["test_target"]
            rev_pack = self._composer.compose(
                task_state=state,
                target_profile=AgentProfileName.REVIEWER,
                profile_config=rev_cfg,
                checkpoint=checkpoint,
                extra=rev_extra_res,
            )
            rev_msg = build_reviewer_work_order(state, causation_id=state.audit.events[-1].event_id)
            rev_res = await runtimes[rev_route.selected_runtime_id].resume(
                checkpoint, rev_pack, rev_msg.budget
            )
            record_agent_telemetry(self._pg, task_id, rev_res)
            target_rev = (
                WorkflowState.APPROVED
                if rev_res.verdict == Verdict.APPROVE
                else WorkflowState.CHANGES_REQUESTED
            )
            state = self._transition(
                state,
                target_state=target_rev,
                event_type="REVIEW_APPROVED" if target_rev == WorkflowState.APPROVED else "REVIEW_CHANGES_REQUESTED",
                payload={"resume_mode": rev_res.resume_mode_used.value, "runtime_id": rev_res.runtime_id},
                mutate=lambda s: self._apply_resumed_review(s, rev_res),
                checkpoint_next_profile=AgentProfileName.DEPLOYMENT if target_rev == WorkflowState.APPROVED else AgentProfileName.DEVELOPER,
                outbox_topic="task.transitioned",
            )
            self._ingestion_worker.process_pending_batch()

        if deploy and state.execution.current_state == WorkflowState.APPROVED:
            return await self.deploy_and_verify(state, artifact_version=artifact_version)
        return state

    @staticmethod
    def _default_next_profile(state: WorkflowState) -> AgentProfileName | None:
        return {
            WorkflowState.PLANNED: AgentProfileName.DEVELOPER,
            WorkflowState.IMPLEMENTING: AgentProfileName.DEVELOPER,
            WorkflowState.IMPLEMENTED: AgentProfileName.QA,
            WorkflowState.QA_VALIDATING: AgentProfileName.QA,
            WorkflowState.REVIEWING: AgentProfileName.REVIEWER,
            WorkflowState.APPROVED: AgentProfileName.DEPLOYMENT,
            WorkflowState.DEPLOYED: AgentProfileName.PRODUCTION_VERIFIER,
        }.get(state)

    @classmethod
    def _apply_resumed_dev(cls, state: TaskState, result: AgentResult) -> None:
        cls._apply_developer_result(state, result)
        state.runtime_invocation.runtime_id = result.runtime_id
        state.runtime_invocation.resume_mode = result.resume_mode_used

    @classmethod
    def _apply_resumed_qa(cls, state: TaskState, result: AgentResult) -> None:
        cls._apply_qa_result(state, result)
        state.runtime_invocation.runtime_id = result.runtime_id
        state.runtime_invocation.resume_mode = result.resume_mode_used

    @classmethod
    def _apply_resumed_review(cls, state: TaskState, result: AgentResult) -> None:
        cls._apply_review_result(state, result)
        state.runtime_invocation.runtime_id = result.runtime_id
        state.runtime_invocation.resume_mode = result.resume_mode_used

    @staticmethod
    def _record_runtime_compaction_meta(state: TaskState, runtime: WorkerRuntime) -> None:
        compactions = getattr(runtime, "simulate_compactions", 0)
        if compactions:
            state.runtime_invocation.runtime_compactions += int(compactions)
        reported_tokens = getattr(runtime, "reported_context_tokens", None)
        if reported_tokens is not None:
            state.runtime_invocation.context_tokens_reported = int(reported_tokens)

    @staticmethod
    def _set_deploy_meta(
        state: TaskState,
        runtime_id: str,
        artifact_version: str,
        environment: str,
    ) -> None:
        state.runtime_invocation.runtime_id = runtime_id
        state.runtime_invocation.status = RuntimeInvocationStatus.ACTIVE
        state.deployment.artifact_version = artifact_version
        state.deployment.environment = environment

    @staticmethod
    def _apply_deploy_outcome(
        state: TaskState,
        status: DeploymentResultStatus,
        artifact_refs: list[Any],
    ) -> None:
        state.deployment.result = status
        if artifact_refs:
            state.artifacts.refs = merge_refs(state.artifacts.refs, artifact_refs)

    @staticmethod
    def _apply_verification_result(state: TaskState, result: Any) -> None:
        state.verification.smoke_tests = list(result.qa_checks)
        state.verification.verdict = result.verdict
        state.artifacts.refs = merge_refs(state.artifacts.refs, result.artifact_refs)
        state.runtime_invocation.status = RuntimeInvocationStatus.COMPLETED

    def _transition(
        self,
        current: TaskState,
        *,
        target_state: WorkflowState,
        event_type: str,
        payload: dict[str, Any],
        mutate: Any = None,
        checkpoint_next_profile: AgentProfileName | None = None,
        outbox_topic: str | None = None,
        extra_outbox: list[Any] | None = None,
        allow_same_state: bool = False,
    ) -> TaskState:
        if current.execution.current_state != target_state or not allow_same_state and target_state not in {
            WorkflowState.REVIEWING,
            WorkflowState.DEPLOYING,
            WorkflowState.ROLLBACK_REQUIRED,
            WorkflowState.IMPLEMENTING,
        }:
            WorkflowStateMachine.assert_transition(current.execution.current_state, target_state)

        expected_version = current.identity.version
        updated = current.model_copy(deep=True)
        updated.identity.version = expected_version + 1
        updated.execution.current_state = target_state
        updated.audit.updated_at = datetime.now(UTC)
        if mutate is not None:
            mutate(updated)

        causation = updated.audit.events[-1].event_id if updated.audit.events else None
        evt = make_event(
            task_id=updated.identity.task_id,
            correlation_id=updated.identity.correlation_id,
            causation_id=causation,
            event_type=event_type,
            actor=self.WRITER_ID,
            state_version=updated.identity.version,
            payload=payload,
        )
        updated.audit.events.append(evt)

        checkpoint = None
        if checkpoint_next_profile is not None:
            checkpoint = build_portable_checkpoint(updated, next_profile=checkpoint_next_profile)
            updated.runtime_invocation.last_checkpoint_event = evt.event_id
            updated.runtime_invocation.portable_checkpoint_ref = checkpoint.checkpoint_id

        outbox_records = list(extra_outbox or [])
        if outbox_topic is not None:
            task_urn = build_urn(
                org=updated.request.repository_ref.org,
                domain=updated.request.repository_ref.domain,
                team=updated.request.repository_ref.team,
                entity_type="task",
                natural_key=f"task:{updated.identity.task_id}",
            )
            outbox_records.append(
                build_outbox_record(
                    topic=outbox_topic,
                    aggregate_type="Task",
                    aggregate_id=updated.identity.task_id,
                    idempotency_key=f"{outbox_topic}:{updated.identity.task_id}:v{updated.identity.version}",
                    payload={
                        "task_id": updated.identity.task_id,
                        "task_urn": task_urn,
                        "state": target_state.value,
                    },
                )
            )

        return self._pg.commit_state_transition(
            writer_id=self.WRITER_ID,
            expected_version=expected_version,
            new_state=updated,
            events=[evt],
            outbox_records=outbox_records,
            checkpoint=checkpoint,
        )

    @staticmethod
    def _set_plan(state: TaskState, branch_name: str) -> None:
        state.implementation.branch_name = branch_name
        state.plan = TaskPlan(
            steps=[
                PlanStep(step_id="step-dev", profile=AgentProfileName.DEVELOPER, objective=state.request.objective),
                PlanStep(step_id="step-qa", profile=AgentProfileName.QA, objective="Independent QA", dependencies=["step-dev"]),
                PlanStep(step_id="step-rev", profile=AgentProfileName.REVIEWER, objective="Independent Review", dependencies=["step-qa"]),
            ],
            dependencies={"step-qa": ["step-dev"], "step-rev": ["step-qa"]},
            selected_profiles=[AgentProfileName.DEVELOPER, AgentProfileName.QA, AgentProfileName.REVIEWER],
            risk="LOW",
        )

    @staticmethod
    def _set_runtime_meta(
        state: TaskState,
        runtime_id: str,
        status: RuntimeInvocationStatus,
    ) -> None:
        state.runtime_invocation.runtime_id = runtime_id
        state.runtime_invocation.status = status
        state.runtime_invocation.resume_mode = ResumeMode.COLD

    @classmethod
    def _start_profile_attempt(cls, state: TaskState, counter_key: str, runtime_id: str) -> None:
        cls._set_runtime_meta(state, runtime_id, RuntimeInvocationStatus.ACTIVE)
        state.execution.attempt_counters[counter_key] = (
            state.execution.attempt_counters.get(counter_key, 0) + 1
        )

    @staticmethod
    def _apply_developer_failure(state: TaskState, result: Any) -> None:
        state.implementation.changed_files = sorted(
            set(state.implementation.changed_files) | set(result.changed_files)
        )
        state.implementation.commits.extend(result.commits)
        state.qa.findings = list(result.findings)
        state.artifacts.refs = merge_refs(state.artifacts.refs, result.artifact_refs)
        state.runtime_invocation.runtime_session_id = result.runtime_session_id
        state.runtime_invocation.status = RuntimeInvocationStatus.COMPLETED

    @staticmethod
    def _apply_developer_result(state: TaskState, result: Any) -> None:
        state.implementation.changed_files = sorted(
            set(state.implementation.changed_files) | set(result.changed_files)
        )
        state.implementation.commits.extend(result.commits)
        state.implementation.developer_tests = sorted(
            set(state.implementation.developer_tests) | set(result.developer_tests)
        )
        state.artifacts.refs = merge_refs(state.artifacts.refs, result.artifact_refs)
        state.runtime_invocation.runtime_session_id = result.runtime_session_id
        state.runtime_invocation.status = RuntimeInvocationStatus.COMPLETED

    @staticmethod
    def _apply_qa_result(
        state: TaskState,
        result: Any,
        *,
        increment_fail_counter: bool = False,
    ) -> None:
        state.qa.checks = list(result.qa_checks)
        state.qa.findings = list(result.findings)
        state.qa.verdict = result.verdict
        if increment_fail_counter:
            state.execution.attempt_counters["qa_fail"] = (
                state.execution.attempt_counters.get("qa_fail", 0) + 1
            )
        state.artifacts.refs = merge_refs(state.artifacts.refs, result.artifact_refs)
        state.runtime_invocation.runtime_session_id = result.runtime_session_id
        state.runtime_invocation.status = RuntimeInvocationStatus.COMPLETED

    @staticmethod
    def _apply_review_result(state: TaskState, result: Any) -> None:
        state.review.findings = list(result.findings)
        state.review.decision = result.verdict
        state.review.iteration += 1
        state.artifacts.refs = merge_refs(state.artifacts.refs, result.artifact_refs)
        state.runtime_invocation.runtime_session_id = result.runtime_session_id
        state.runtime_invocation.status = RuntimeInvocationStatus.COMPLETED

    def _prepare_qa_memory_outbox(
        self,
        state: TaskState,
        qa_result: Any,
        commit_sha: str,
    ) -> list[Any]:
        repo_ref = state.request.repository_ref
        candidates = self._extractor.extract(
            result=qa_result,
            repository=repo_ref.repo_name,
            branch=state.implementation.branch_name or repo_ref.base_branch,
            commit=commit_sha,
        )
        outbox: list[Any] = []
        for cand in candidates:
            decision = self._memory_policy.evaluate_candidate(
                cand,
                qa_confirmed=(qa_result.verdict == Verdict.PASS),
            )
            if not decision.accepted:
                continue
            status = (
                MemoryStatus.ACTIVE
                if decision.target_status == MemoryStatus.VALIDATED
                else decision.target_status
            )
            urn = build_urn(
                org=repo_ref.org,
                domain=repo_ref.domain,
                team=repo_ref.team,
                entity_type=cand.type.value.lower(),
                natural_key=f"{state.identity.task_id}:{cand.candidate_id}",
            )
            entry = MemoryEntry(
                memory_id=urn,
                scope_type=cand.proposed_scope,
                scope_id=cand.scope_id,
                type=cand.type,
                name=(cand.summary or cand.statement)[:80],
                statement=cand.statement,
                summary=cand.summary or cand.statement,
                provenance=MemoryProvenance(
                    agent_profile=cand.producer_profile,
                    runtime_id=cand.runtime_id,
                    task_id=state.identity.task_id,
                ),
                evidence_refs=cand.evidence_refs,
                validity=cand.repository_validity,
                confidence=cand.confidence,
                status=status,
                shareability=decision.shareability,
                classification=decision.classification,
            )
            outbox.append(
                build_outbox_record(
                    topic="memory.entry.upserted",
                    aggregate_type=entry.type.value,
                    aggregate_id=entry.memory_id,
                    idempotency_key=f"memory.upsert:{state.identity.task_id}:{cand.candidate_id}",
                    payload={"entry": entry.model_dump(mode="json")},
                )
            )
        return outbox
