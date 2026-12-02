"""Bounded delegation rules (D06: max_depth=2, max_children=3, max_total=12, max_high_reasoning=2)."""

from __future__ import annotations

from control_plane.config import load_profile_config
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
        max_concurrent_high_reasoning: int = 2,
        max_child_wall_time_seconds: int = 480,
        max_tool_calls_per_child: int = 25,
        child_spawn_budget_fraction: float = 0.35,
    ) -> None:
        self.max_depth = max_depth
        self.max_children_per_parent = max_children_per_parent
        self.max_total_agents_per_task = max_total_agents_per_task
        self.max_review_fix_iterations = max_review_fix_iterations
        self.max_parallel_invocations = max_parallel_invocations
        self.max_concurrent_high_reasoning = max_concurrent_high_reasoning
        self.max_child_wall_time_seconds = max_child_wall_time_seconds
        self.max_tool_calls_per_child = max_tool_calls_per_child
        self.child_spawn_budget_fraction = child_spawn_budget_fraction

    def validate_spawn(
        self,
        task_state: TaskState,
        *,
        parent_invocation_id: str | None,
        requested_depth: int,
        target_profile: AgentProfileName,
        completed_specialists: set[AgentProfileName] | None = None,
        parent_profile: AgentProfileName | None = None,
    ) -> None:
        if task_state.budgets.compaction_triggered:
            raise DelegationViolationError(
                "New child spawns blocked after 80% token compaction threshold (D06/S7)"
            )
        if requested_depth > self.max_depth:
            raise DelegationViolationError(
                f"Requested depth {requested_depth} exceeds max_depth={self.max_depth} (S5/A11)"
            )
        if parent_profile is not None:
            parent_cfg = load_profile_config(parent_profile)
            if parent_cfg.can_spawn and target_profile not in parent_cfg.can_spawn:
                raise DelegationViolationError(
                    f"Profile {parent_profile.value} is not allowed to spawn {target_profile.value}"
                )
            if not parent_cfg.can_spawn and parent_profile != AgentProfileName.SUPERVISOR:
                raise DelegationViolationError(
                    f"Profile {parent_profile.value} cannot spawn child specialists"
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

        # Enforce max_concurrent_high_reasoning <= 2 (D06)
        target_cfg = load_profile_config(target_profile)
        if target_cfg.reasoning_tier == "high":
            active_high = sum(
                1
                for inv in task_state.execution.active_invocations
                if load_profile_config(inv.profile).reasoning_tier == "high"
            )
            if active_high + 1 > self.max_concurrent_high_reasoning:
                raise DelegationViolationError(
                    f"Concurrent high-reasoning limit {self.max_concurrent_high_reasoning} exceeded (D06)"
                )

        active_profiles = {inv.profile for inv in task_state.execution.active_invocations}
        if target_profile in active_profiles or (
            completed_specialists and target_profile in completed_specialists
        ):
            raise DelegationViolationError(
                f"Duplicate specialist spawn rejected for {target_profile.value} (S6)"
            )

    def cap_child_budget(
        self,
        task_state: TaskState,
        *,
        requested_tokens: int | None = None,
        requested_seconds: int | None = None,
        requested_tool_calls: int | None = None,
    ) -> tuple[int, int, int]:
        max_tokens = max(1, int(task_state.budgets.max_tokens * self.child_spawn_budget_fraction))
        tokens = min(requested_tokens, max_tokens) if requested_tokens is not None else max_tokens
        seconds = (
            min(requested_seconds, self.max_child_wall_time_seconds)
            if requested_seconds is not None
            else self.max_child_wall_time_seconds
        )
        tools = (
            min(requested_tool_calls, self.max_tool_calls_per_child)
            if requested_tool_calls is not None
            else self.max_tool_calls_per_child
        )
        return tokens, seconds, tools
