"""Deterministic WorkflowState machine (Addendum A.1)."""

from __future__ import annotations

from control_plane.domain.enums import WorkflowState
from control_plane.domain.errors import InvalidStateTransitionError

ALLOWED_TRANSITIONS: dict[WorkflowState, set[WorkflowState]] = {
    WorkflowState.RECEIVED: {WorkflowState.PLANNED, WorkflowState.FAILED},
    WorkflowState.PLANNED: {WorkflowState.IMPLEMENTING, WorkflowState.FAILED},
    WorkflowState.IMPLEMENTING: {
        WorkflowState.IMPLEMENTING,
        WorkflowState.IMPLEMENTED,
        WorkflowState.FAILED,
    },
    WorkflowState.IMPLEMENTED: {WorkflowState.QA_VALIDATING, WorkflowState.FAILED},
    WorkflowState.QA_VALIDATING: {
        WorkflowState.QA_FAILED,
        WorkflowState.REVIEWING,
        WorkflowState.FAILED,
    },
    WorkflowState.QA_FAILED: {WorkflowState.IMPLEMENTING, WorkflowState.FAILED},
    WorkflowState.REVIEWING: {
        WorkflowState.REVIEWING,
        WorkflowState.CHANGES_REQUESTED,
        WorkflowState.APPROVED,
        WorkflowState.FAILED,
    },
    WorkflowState.CHANGES_REQUESTED: {WorkflowState.IMPLEMENTING, WorkflowState.FAILED},
    WorkflowState.APPROVED: {WorkflowState.DEPLOYING, WorkflowState.FAILED},
    WorkflowState.DEPLOYING: {WorkflowState.DEPLOYED, WorkflowState.FAILED},
    WorkflowState.DEPLOYED: {
        WorkflowState.VERIFYING,
        WorkflowState.ROLLBACK_REQUIRED,
        WorkflowState.FAILED,
    },
    WorkflowState.VERIFYING: {
        WorkflowState.COMPLETED,
        WorkflowState.ROLLBACK_REQUIRED,
        WorkflowState.FAILED,
    },
    WorkflowState.COMPLETED: {WorkflowState.RECALLED},
    WorkflowState.ROLLBACK_REQUIRED: {WorkflowState.FAILED, WorkflowState.COMPLETED},
    WorkflowState.FAILED: set(),
    WorkflowState.RECALLED: set(),
}


class WorkflowStateMachine:
    @staticmethod
    def can_transition(current: WorkflowState, target: WorkflowState) -> bool:
        return target in ALLOWED_TRANSITIONS.get(current, set())

    @staticmethod
    def assert_transition(current: WorkflowState, target: WorkflowState) -> None:
        if not WorkflowStateMachine.can_transition(current, target):
            raise InvalidStateTransitionError(
                f"Illegal workflow transition: {current.value} -> {target.value}",
                details={"current": current.value, "target": target.value},
            )
