"""Unit tests for Increment I0: Domain contracts, URNs, Ontology, Bindings, and YAML configs."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from control_plane.config import (
    load_profile_config,
    load_runtime_policies,
    load_tool_policies,
)
from control_plane.domain import (
    AbstractContract,
    AgentMessage,
    AgentProfileName,
    ArtifactRef,
    BindingSlotKind,
    Capability,
    ControlPlaneError,
    MessageType,
    NodeLabel,
    RelationshipType,
    RepositoryRef,
    RequiredBindingSlot,
    ScopeLevel,
    TaskIdentity,
    TaskRequest,
    TaskState,
    WorkflowState,
    build_urn,
    validate_relationship_type,
    validate_urn,
)


def test_urn_build_deterministic_and_validate() -> None:
    urn1 = build_urn(
        org="Acme-Org",
        domain="Core",
        team="Platform",
        entity_type="Lesson",
        natural_key="repo:calc:lesson-1",
    )
    urn2 = build_urn(
        org="acme-org",
        domain="core",
        team="platform",
        entity_type="lesson",
        natural_key="repo:calc:lesson-1",
    )
    assert urn1 == urn2
    parsed = validate_urn(urn1)
    assert parsed.org == "acme-org"
    assert parsed.entity_type == "lesson"
    assert len(parsed.ulid) == 26

    with pytest.raises(ControlPlaneError):
        validate_urn("urn:invalid:123")


def test_ontology_rejects_related_to() -> None:
    assert validate_relationship_type("DEPENDS_ON") == RelationshipType.DEPENDS_ON
    assert NodeLabel.LESSON.value == "Lesson"
    with pytest.raises(ControlPlaneError) as exc:
        validate_relationship_type("RELATED_TO")
    assert exc.value.code == "FORBIDDEN_RELATIONSHIP_TYPE"


def test_task_state_and_artifact_validation() -> None:
    state = TaskState(
        identity=TaskIdentity(task_id="task-001", correlation_id="corr-001"),
        request=TaskRequest(
            objective="Implement addition helper",
            acceptance_criteria=["pytest passes"],
            repository_ref=RepositoryRef(repo_name="demo", repo_path="/tmp/demo"),
        ),
    )
    assert state.execution.current_state == WorkflowState.RECEIVED
    assert state.budgets.max_total_agents == 12
    assert state.runtime_invocation.telemetry_latency_ms is None

    with pytest.raises(ValidationError):
        ArtifactRef(
            artifact_id="a1",
            uri="s3://bucket/key",
            sha256="not-a-valid-sha",
            size_bytes=10,
            summary="bad",
        )


def test_agent_message_and_abstract_binding_contract() -> None:
    msg = AgentMessage(
        message_id="m1",
        task_id="t1",
        correlation_id="c1",
        sender_profile=AgentProfileName.SUPERVISOR,
        recipient_profile=AgentProfileName.DEVELOPER,
        message_type=MessageType.WORK_ORDER,
        objective="Implement feature X",
        requested_action="implement",
    )
    assert msg.budget.max_tool_calls == 25

    contract = AbstractContract(
        statement="Run pytest before merge",
        required_bindings=[
            RequiredBindingSlot(
                slot_name="verification_command",
                kind=BindingSlotKind.TOOL_CAPABILITY,
                expected_capability=Capability.UNIT_TEST,
            )
        ],
    )
    assert len(contract.required_bindings) == 1
    assert ScopeLevel.L1_TEAM.value == "L1_TEAM"


def test_yaml_profiles_and_hard_ceiling_policies() -> None:
    dev = load_profile_config(AgentProfileName.DEVELOPER)
    assert Capability.CODE_WRITE in dev.required_capabilities
    assert dev.ordered_candidates == ["antigravity", "copilot", "claude_code", "codex", "adk_native"]
    assert dev.context_token_budget == 60000

    qa = load_profile_config(AgentProfileName.QA)
    assert Capability.STATIC_ANALYSIS in qa.required_capabilities

    rt_policy = load_runtime_policies()
    assert rt_policy["hard_ceiling"]["deny_unvalidated_lessons"] is True
    assert rt_policy["hard_ceiling"]["max_depth"] == 2

    tool_policy = load_tool_policies()
    assert "main" in tool_policy["hard_ceiling"]["protected_branches"]
