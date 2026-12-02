"""Supervisor single-writer orchestrator (ADR-002, ADR-003, ADR-011, ADR-014)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from ulid import ULID

from control_plane.agents.developer import build_developer_work_order
from control_plane.agents.qa import build_qa_work_order
from control_plane.agents.reviewer import build_reviewer_work_order
from control_plane.artifacts.manifest import merge_refs
from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.config import load_profile_config
from control_plane.context.context_builder import ContextComposer
from control_plane.context.portable_checkpoint import build_portable_checkpoint
from control_plane.domain.enums import (
    AgentProfileName,
    ResumeMode,
    RuntimeInvocationStatus,
    Verdict,
    WorkflowState,
)
from control_plane.domain.messages import InvocationBudget
from control_plane.domain.task_state import (
    PlanStep,
    TaskIdentity,
    TaskPlan,
    TaskRequest,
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
from control_plane.orchestration.message_bus import InProcessMessageBus
from control_plane.orchestration.state_machine import WorkflowStateMachine
from control_plane.persistence.outbox import build_outbox_record
from control_plane.persistence.postgres_state import PostgresStateStore
from control_plane.retrieval.overlay_simulator import ScenarioDelta
from control_plane.retrieval.retrieval_api import RetrievalAPI, RetrievalRequest
from control_plane.runtimes.adk_native import ADKNativeRuntime
from control_plane.runtimes.contracts import WorkerRuntime
from control_plane.runtimes.router import RuntimeRouter
from control_plane.tools.policy import ToolPolicyEngine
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
    ) -> None:
        self._pg = pg_store
        self._neo4j = neo4j_provider
        self._retrieval = retrieval_api
        self._artifacts = artifact_store
        self._external_runtimes = dict(external_runtimes or {})
        self._topology_sync = TopologySyncWorker(neo4j_provider)
        self._ingestion_worker = KnowledgeIngestionWorker(pg_store, neo4j_provider)
        self._composer = ContextComposer()
        self._extractor = RuntimeMemoryExtractor()
        self._memory_policy = MemoryPolicy()
        self._budget_enforcer = BudgetEnforcer()
        self._bus = InProcessMessageBus()

    @property
    def message_bus(self) -> InProcessMessageBus:
        return self._bus

    async def run_to_approval(
        self,
        request: TaskRequest,
        *,
        task_id: str | None = None,
        planned_edits: dict[str, str] | None = None,
    ) -> TaskState:
        tid = task_id or f"task-{ULID()}"
        corr_id = f"corr-{ULID()}"
        repo_ref = request.repository_ref

        # 1. RECEIVED (v1)
        state = TaskState(
            identity=TaskIdentity(task_id=tid, correlation_id=corr_id, version=1),
            request=request,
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

        # 2. Automated Topology Sync + Isolated LocalBranchWorkspace -> PLANNED (v2)
        topo_summary = self._topology_sync.sync_repository(
            repo_ref.repo_path,
            org=repo_ref.org,
            domain=repo_ref.domain,
            team=repo_ref.team,
            repo_name=repo_ref.repo_name,
        )
        workspace = LocalBranchWorkspace(
            repo_ref.repo_path,
            task_id=tid,
            base_branch=repo_ref.base_branch,
        )
        ws_info = workspace.info()
        tool_policy = ToolPolicyEngine()
        registry = ToolRegistry(tool_policy)
        registry.register_provider(FilesystemToolProvider(workspace, self._artifacts))
        registry.register_provider(GitToolProvider(workspace, self._artifacts))
        registry.register_provider(ShellBuildTestToolProvider(workspace, self._artifacts))

        runtimes: dict[str, WorkerRuntime] = {
            "adk_native": ADKNativeRuntime(registry),
            **self._external_runtimes,
        }
        router = RuntimeRouter(
            runtimes=runtimes,
            tool_registry=registry,
            policy_engine=tool_policy,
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

        # 3. IMPLEMENTING (v3) -> invoke Developer -> IMPLEMENTED (v4)
        dev_profile_cfg = load_profile_config(AgentProfileName.DEVELOPER)
        dev_route = router.select_runtime(dev_profile_cfg)
        state = self._transition(
            state,
            target_state=WorkflowState.IMPLEMENTING,
            event_type="DEVELOPER_DISPATCHED",
            payload={
                "runtime_id": dev_route.selected_runtime_id,
                "provenance": {k.value: v for k, v in dev_route.capability_report.provenance.items()},
            },
            mutate=lambda s: self._set_runtime_meta(s, dev_route.selected_runtime_id, RuntimeInvocationStatus.ACTIVE),
        )

        dev_retrieval = self._retrieval.retrieve(
            RetrievalRequest(
                query=MemoryQuery(
                    query_text=request.objective,
                    org=repo_ref.org,
                    repository=repo_ref.repo_name,
                    current_commit=ws_info.head_commit,
                    allowed_scopes=[ScopeLevel.L0_EXECUTION, ScopeLevel.L1_TEAM],
                    deny_unvalidated_lessons=True,
                )
            )
        )
        dev_pack = self._composer.compose(
            task_state=state,
            target_profile=AgentProfileName.DEVELOPER,
            retrieval_response=dev_retrieval,
            profile_config=dev_profile_cfg,
            extra={"planned_edits": planned_edits or {}},
        )
        dev_msg = build_developer_work_order(
            state,
            causation_id=state.audit.events[-1].event_id,
            budget=InvocationBudget(
                max_tokens=dev_profile_cfg.context_token_budget,
                max_seconds=dev_profile_cfg.max_wall_time_seconds,
                max_tool_calls=dev_profile_cfg.max_tool_calls,
            ),
        )
        self._bus.publish(dev_msg)

        dev_runtime = runtimes[dev_route.selected_runtime_id]
        dev_result = await dev_runtime.invoke(
            AgentProfileName.DEVELOPER,
            dev_pack,
            dev_msg.budget,
        )
        record_agent_telemetry(self._pg, tid, dev_result)
        self._budget_enforcer.record_usage(
            state,
            tokens=dev_result.tokens_used,
            tool_calls=dev_result.tool_calls_used,
            wall_seconds=dev_result.duration_ms / 1000.0,
        )

        state = self._transition(
            state,
            target_state=WorkflowState.IMPLEMENTED,
            event_type="TASK_IMPLEMENTED",
            payload={
                "runtime_id": dev_result.runtime_id,
                "changed_files": dev_result.changed_files,
                "commits": dev_result.commits,
            },
            mutate=lambda s: self._apply_developer_result(s, dev_result),
            checkpoint_next_profile=AgentProfileName.QA,
        )

        # 4. QA_VALIDATING (v5) -> Ephemeral Overlay + QA -> REVIEWING (v6)
        qa_profile_cfg = load_profile_config(AgentProfileName.QA)
        qa_route = router.select_runtime(qa_profile_cfg)
        state = self._transition(
            state,
            target_state=WorkflowState.QA_VALIDATING,
            event_type="QA_DISPATCHED",
            payload={"runtime_id": qa_route.selected_runtime_id},
            mutate=lambda s: self._set_runtime_meta(s, qa_route.selected_runtime_id, RuntimeInvocationStatus.ACTIVE),
        )

        head_after_dev = dev_result.commits[-1] if dev_result.commits else workspace.info().head_commit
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
        qa_pack = self._composer.compose(
            task_state=state,
            target_profile=AgentProfileName.QA,
            retrieval_response=qa_retrieval,
            profile_config=qa_profile_cfg,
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

        # Extract QA memory candidates and emit validated entries via PostgreSQL Outbox (ADR-011)
        qa_outbox = self._prepare_qa_memory_outbox(state, qa_result, head_after_dev)

        if qa_result.verdict != Verdict.PASS:
            state = self._transition(
                state,
                target_state=WorkflowState.QA_FAILED,
                event_type="QA_FAILED",
                payload={"findings": [f.summary for f in qa_result.findings]},
                mutate=lambda s: self._apply_qa_result(s, qa_result),
                extra_outbox=qa_outbox,
                checkpoint_next_profile=AgentProfileName.DEVELOPER,
            )
            return state

        state = self._transition(
            state,
            target_state=WorkflowState.REVIEWING,
            event_type="QA_PASSED",
            payload={"checks": [c.check_name for c in qa_result.qa_checks]},
            mutate=lambda s: self._apply_qa_result(s, qa_result),
            extra_outbox=qa_outbox,
            checkpoint_next_profile=AgentProfileName.REVIEWER,
        )

        # 5. REVIEWING -> Reviewer -> APPROVED (v7)
        rev_profile_cfg = load_profile_config(AgentProfileName.REVIEWER)
        rev_route = router.select_runtime(rev_profile_cfg)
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
        rev_pack = self._composer.compose(
            task_state=state,
            target_profile=AgentProfileName.REVIEWER,
            retrieval_response=rev_retrieval,
            profile_config=rev_profile_cfg,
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

        target_after_review = (
            WorkflowState.APPROVED
            if rev_result.verdict == Verdict.APPROVE
            else WorkflowState.CHANGES_REQUESTED
        )
        state = self._transition(
            state,
            target_state=target_after_review,
            event_type="REVIEW_APPROVED" if target_after_review == WorkflowState.APPROVED else "REVIEW_CHANGES_REQUESTED",
            payload={"decision": rev_result.verdict.value, "summary": rev_result.summary},
            mutate=lambda s: self._apply_review_result(s, rev_result),
            checkpoint_next_profile=AgentProfileName.DEPLOYMENT if target_after_review == WorkflowState.APPROVED else AgentProfileName.DEVELOPER,
            outbox_topic="task.transitioned",
        )

        # Drain outbox asynchronously -> Neo4j (ADR-011)
        self._ingestion_worker.process_pending_batch()
        return state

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
    ) -> TaskState:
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

    @staticmethod
    def _apply_developer_result(state: TaskState, result: Any) -> None:
        state.implementation.changed_files = sorted(set(result.changed_files))
        state.implementation.commits.extend(result.commits)
        state.implementation.developer_tests = sorted(set(result.developer_tests))
        state.artifacts.refs = merge_refs(state.artifacts.refs, result.artifact_refs)
        state.runtime_invocation.runtime_session_id = result.runtime_session_id
        state.runtime_invocation.status = RuntimeInvocationStatus.COMPLETED

    @staticmethod
    def _apply_qa_result(state: TaskState, result: Any) -> None:
        state.qa.checks = list(result.qa_checks)
        state.qa.findings = list(result.findings)
        state.qa.verdict = result.verdict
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
