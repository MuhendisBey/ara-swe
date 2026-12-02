"""Budget enforcement & compaction trigger (D06: 80% compaction, 35% child cap)."""

from __future__ import annotations

from control_plane.domain.errors import BudgetExceededError
from control_plane.domain.task_state import TaskState


class BudgetEnforcer:
    def __init__(
        self,
        *,
        compaction_trigger_ratio: float = 0.80,
        child_spawn_budget_fraction: float = 0.35,
    ) -> None:
        self.compaction_trigger_ratio = compaction_trigger_ratio
        self.child_spawn_budget_fraction = child_spawn_budget_fraction

    def record_usage(
        self,
        task_state: TaskState,
        *,
        tokens: int = 0,
        tool_calls: int = 0,
        wall_seconds: float = 0.0,
    ) -> bool:
        task_state.budgets.tokens_used += max(0, tokens)
        task_state.budgets.tool_calls += max(0, tool_calls)
        task_state.budgets.wall_time_seconds += max(0.0, wall_seconds)

        if task_state.budgets.tokens_used > task_state.budgets.max_tokens:
            raise BudgetExceededError(
                f"Task {task_state.identity.task_id} exceeded max_tokens ({task_state.budgets.tokens_used} > {task_state.budgets.max_tokens})"
            )
        if task_state.budgets.wall_time_seconds > task_state.budgets.max_wall_time_seconds:
            raise BudgetExceededError(
                f"Task {task_state.identity.task_id} exceeded max_wall_time_seconds"
            )

        ratio = task_state.budgets.tokens_used / task_state.budgets.max_tokens
        if ratio >= self.compaction_trigger_ratio:
            task_state.budgets.compaction_triggered = True
            return True
        return False

    def max_child_token_budget(self, task_state: TaskState) -> int:
        return int(task_state.budgets.max_tokens * self.child_spawn_budget_fraction)
