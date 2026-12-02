"""Bounded delegation rules (D06: max_depth=2, max_children=3, max_total=12)."""

from __future__ import annotations

from control_plane.domain.enums import AgentProfileName
from control_plane.domain.errors import DelegationViolationError
from control_plane.domain.task_state import TaskState


class DelegationGuard:
    def __init__(
        self,
        *,
        max_depth: int = 2,
        max_children_per_parent: int = 3,
        max_total_agents_per_task: int = 12,
        max_review_fix_iterations: int = 3,
        max_parallel_invocations: int = 4,
    ) -> None:
        self.max_depth = max_depth
        self.max_children_per_parent = max_children_per_parent
        self.max_total_agents_per_task = max_total_agents_per_task
        self.max_review_fix_iterations = max_review_fix_iterations
        self.max_parallel_invocations = max_parallel_invocations

    def validate_spawn(
        self,
        task_state: TaskState,
        *,
        parent_invocation_id: str | None,
        requested_depth: int,
        target_profile: AgentProfileName,
        completed_specialists: set[AgentProfileName] | None = None,
    ) -> None:
        if task_state.budgets.compaction_triggered:
            raise DelegationViolationError(
                "New child spawns blocked after 80% token compaction threshold (D06)"
            )
        if requested_depth > self.max_depth:
            raise DelegationViolationError(
                f"Requested depth {requested_depth} exceeds max_depth={self.max_depth} (S5/A11)"
            )
        if task_state.budgets.child_count + 1 > self.max_total_agents_per_task:
            raise DelegationViolationError(
                f"Total agents limit {self.max_total_agents_per_task} reached"
            )
        if parent_invocation_id is not None:
            siblings = [
                inv
                for inv in task_state.execution.active_invocations
                if inv.parent_invocation_id == parent_invocation_id
            ]
            if len(siblings) >= self.max_children_per_parent:
                raise DelegationViolationError(
                    f"Parent {parent_invocation_id} reached max_children_per_parent={self.max_children_per_parent}"
                )
        active_profiles = {inv.profile for inv in task_state.execution.active_invocations}
        if target_profile in active_profiles or (
            completed_specialists and target_profile in completed_specialists
        ):
            raise DelegationViolationError(
                f"Duplicate specialist spawn rejected for {target_profile.value} (S6)"
            )
