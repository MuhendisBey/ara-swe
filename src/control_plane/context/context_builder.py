"""Role-specific ContextComposer combining PG intra-task truth + Neo4j Retrieval API (ADR-014)."""

from __future__ import annotations

from control_plane.config import ProfileConfig, load_profile_config
from control_plane.context.compaction import compact_context_pack
from control_plane.context.portable_checkpoint import build_portable_checkpoint
from control_plane.domain.enums import AgentProfileName
from control_plane.domain.task_state import TaskState
from control_plane.memory.builtin_contracts import (
    contract_paths_present,
    match_builtin_contract_hits,
)
from control_plane.retrieval.retrieval_api import RetrievalResponse
from control_plane.runtimes.contracts import ContextPack, PortableCheckpoint


class ContextComposer:
    """Builds compact, role-specific ContextPacks from canonical TaskState + RetrievalResponse."""

    def compose(
        self,
        *,
        task_state: TaskState,
        target_profile: AgentProfileName,
        retrieval_response: RetrievalResponse | None = None,
        profile_config: ProfileConfig | None = None,
        checkpoint: PortableCheckpoint | None = None,
        extra: dict | None = None,
    ) -> ContextPack:
        cfg = profile_config or load_profile_config(target_profile)
        unresolved = list(task_state.qa.findings) + list(task_state.review.findings)

        # Intra-task truth comes synchronously from PostgreSQL TaskState + ArtifactManifest (ADR-014)
        # Cross-task knowledge + SIMULATED_IMPACT comes from RetrievalResponse (never raw transcripts)
        hits = list(retrieval_response.hits) if retrieval_response else []
        builtin_hits = match_builtin_contract_hits(
            [
                task_state.request.objective,
                *task_state.request.acceptance_criteria,
                *task_state.implementation.changed_files,
                *contract_paths_present(task_state.request.repository_ref.repo_path),
            ],
            org=task_state.request.repository_ref.org,
            domain=task_state.request.repository_ref.domain,
            team=task_state.request.repository_ref.team,
        )
        if builtin_hits:
            seen_ids = {h.entry.memory_id for h in hits}
            prepend = [h for h in builtin_hits if h.entry.memory_id not in seen_ids]
            hits = prepend + hits
        impacts = (
            [item.model_dump(mode="json") for item in retrieval_response.simulated_impacts]
            if retrieval_response
            else []
        )

        # Role boundary hygiene: strip any conversation/transcript keys from extra
        sanitized_extra = {
            k: v
            for k, v in (extra or {}).items()
            if k not in {"conversation_history", "raw_transcript", "messages", "vendor_session"}
        }

        token_budget = cfg.context_token_budget
        if target_profile == AgentProfileName.DEVELOPER and unresolved:
            sanitized_extra["retry_delta"] = {
                "is_retry": True,
                "qa_verdict": task_state.qa.verdict.value,
                "review_decision": task_state.review.decision.value,
                "review_iteration": task_state.review.iteration,
                "changed_files": list(task_state.implementation.changed_files),
                "commits": list(task_state.implementation.commits[-3:]),
                "unresolved_findings": [f.model_dump(mode="json") for f in unresolved],
            }
            token_budget = min(cfg.context_token_budget, max(12000, int(cfg.context_token_budget * 0.6)))

        pack = ContextPack(
            task_id=task_state.identity.task_id,
            correlation_id=task_state.identity.correlation_id,
            target_profile=target_profile,
            workflow_state=task_state.execution.current_state,
            objective=task_state.request.objective,
            acceptance_criteria=list(task_state.request.acceptance_criteria),
            repository_path=task_state.request.repository_ref.repo_path,
            branch_name=task_state.implementation.branch_name,
            changed_files=list(task_state.implementation.changed_files),
            modified_symbols=list(task_state.implementation.modified_symbols),
            unresolved_findings=unresolved,
            artifact_refs=list(task_state.artifacts.refs),
            retrieved_knowledge=hits,
            simulated_impact=impacts,
            checkpoint=checkpoint or build_portable_checkpoint(task_state, next_profile=target_profile),
            token_budget=token_budget,
            extra=sanitized_extra,
        )
        return compact_context_pack(pack)
