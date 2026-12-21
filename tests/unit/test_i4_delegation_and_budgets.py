"""Unit tests for Increment I4: BudgetEnforcer (80% compaction) and DelegationGuard (D06)."""

from __future__ import annotations

import pytest

from control_plane.domain import (
    ActiveInvocation,
    AgentProfileName,
    BudgetExceededError,
    DelegationViolationError,
    RepositoryRef,
    TaskIdentity,
    TaskRequest,
    TaskState,
)
from control_plane.orchestration.budgets import BudgetEnforcer
from control_plane.orchestration.delegation import DelegationGuard


def _make_task(*, max_tokens: int = 1000) -> TaskState:
    state = TaskState(
        identity=TaskIdentity(task_id="t-i4", correlation_id="c-i4"),
        request=TaskRequest(
            objective="Test budgets and delegation",
            repository_ref=RepositoryRef(repo_name="demo", repo_path="/tmp/demo"),
        ),
    )
    state.budgets.max_tokens = max_tokens
    return state


def test_budget_enforcer_80_percent_compaction_and_exceeded() -> None:
    state = _make_task(max_tokens=1000)
    enforcer = BudgetEnforcer(compaction_trigger_ratio=0.80, child_spawn_budget_fraction=0.35)
    assert enforcer.max_child_token_budget(state) == 350

    assert enforcer.record_usage(state, tokens=500, tool_calls=2) is False
    assert state.budgets.compaction_triggered is False

    assert enforcer.record_usage(state, tokens=350, tool_calls=1) is True
    assert state.budgets.compaction_triggered is True

    with pytest.raises(BudgetExceededError):
        enforcer.record_usage(state, tokens=200)


def test_delegation_guard_enforces_d06_limits() -> None:
    guard = DelegationGuard()
    state = _make_task(max_tokens=10000)

    # Depth 3 rejected (S5/A11)
    with pytest.raises(DelegationViolationError):
        guard.validate_spawn(
            state,
            parent_invocation_id="inv-p",
            requested_depth=3,
            target_profile=AgentProfileName.REPOSITORY_EXPLORER,
            parent_profile=AgentProfileName.DEVELOPER,
        )

    # Child token cap <= 35%
    tokens, secs, tools = guard.cap_child_budget(state, requested_tokens=9000)
    assert tokens == 3500
    assert secs == 480
    assert tools == 25

    # Concurrent high-reasoning limit <= 2
    state.execution.active_invocations = [
        ActiveInvocation(invocation_id="i1", profile=AgentProfileName.DEVELOPER, runtime_id="adk_native", depth=1),
        ActiveInvocation(invocation_id="i2", profile=AgentProfileName.REVIEWER, runtime_id="adk_native", depth=1),
    ]
    with pytest.raises(DelegationViolationError):
        guard.validate_spawn(
            state,
            parent_invocation_id="i1",
            requested_depth=2,
            target_profile=AgentProfileName.DEBUGGER,
            parent_profile=AgentProfileName.DEVELOPER,
        )

    # Compaction triggered blocks new child spawns (S7)
    state.execution.active_invocations = []
    state.budgets.compaction_triggered = True
    with pytest.raises(DelegationViolationError):
        guard.validate_spawn(
            state,
            parent_invocation_id="inv-p",
            requested_depth=2,
            target_profile=AgentProfileName.REPOSITORY_EXPLORER,
            parent_profile=AgentProfileName.DEVELOPER,
        )
