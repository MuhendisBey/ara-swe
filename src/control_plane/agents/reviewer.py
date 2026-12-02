"""Reviewer role work-order builder (independent diff & evidence review)."""

from __future__ import annotations

from ulid import ULID

from control_plane.domain.enums import AgentProfileName, MessageType
from control_plane.domain.messages import AgentMessage, InvocationBudget
from control_plane.domain.task_state import TaskState


def build_reviewer_work_order(
    task_state: TaskState,
    *,
    causation_id: str | None = None,
    budget: InvocationBudget | None = None,
) -> AgentMessage:
    return AgentMessage(
        message_id=f"msg-{ULID()}",
        task_id=task_state.identity.task_id,
        correlation_id=task_state.identity.correlation_id,
        causation_id=causation_id,
        sender_profile=AgentProfileName.SUPERVISOR,
        recipient_profile=AgentProfileName.REVIEWER,
        message_type=MessageType.WORK_ORDER,
        objective=f"Review diff and QA evidence for: {task_state.request.objective}",
        context_refs=[r.artifact_id for r in task_state.artifacts.refs],
        artifact_refs=list(task_state.artifacts.refs),
        requested_action="review_diff_and_approve",
        budget=budget or InvocationBudget(max_tokens=32000, max_seconds=480, max_tool_calls=25),
    )
