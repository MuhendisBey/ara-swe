"""Production Verifier role contract placeholder (full verification implemented in Increment I5)."""

from __future__ import annotations

from ulid import ULID

from control_plane.domain.enums import AgentProfileName, MessageType
from control_plane.domain.messages import AgentMessage, InvocationBudget
from control_plane.domain.task_state import TaskState


def build_verifier_work_order(
    task_state: TaskState,
    *,
    causation_id: str | None = None,
) -> AgentMessage:
    return AgentMessage(
        message_id=f"msg-{ULID()}",
        task_id=task_state.identity.task_id,
        correlation_id=task_state.identity.correlation_id,
        causation_id=causation_id,
        sender_profile=AgentProfileName.SUPERVISOR,
        recipient_profile=AgentProfileName.PRODUCTION_VERIFIER,
        message_type=MessageType.WORK_ORDER,
        objective=f"Verify deployed production health for: {task_state.request.objective}",
        artifact_refs=list(task_state.artifacts.refs),
        requested_action="verify_production_smoke",
        budget=InvocationBudget(max_tokens=24000, max_seconds=480, max_tool_calls=25),
    )
