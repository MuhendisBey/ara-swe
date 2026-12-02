"""PortableCheckpoint builder (ADR-007: runtime-agnostic resume state)."""

from __future__ import annotations

from ulid import ULID

from control_plane.domain.enums import AgentProfileName
from control_plane.domain.task_state import TaskState
from control_plane.runtimes.contracts import PortableCheckpoint


def build_portable_checkpoint(
    task_state: TaskState,
    *,
    next_profile: AgentProfileName | None = None,
) -> PortableCheckpoint:
    unresolved_findings = list(task_state.qa.findings) + list(task_state.review.findings)
    return PortableCheckpoint(
        checkpoint_id=f"ckpt-{ULID()}",
        task_id=task_state.identity.task_id,
        correlation_id=task_state.identity.correlation_id,
        state_version=task_state.identity.version,
        workflow_state=task_state.execution.current_state,
        next_profile=next_profile,
        objective=task_state.request.objective,
        branch_name=task_state.implementation.branch_name,
        commits=list(task_state.implementation.commits),
        changed_files=list(task_state.implementation.changed_files),
        unresolved_findings=unresolved_findings,
        artifact_refs=list(task_state.artifacts.refs),
    )
