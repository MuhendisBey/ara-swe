"""Google ADK Control Plane root_agent entrypoint (ADR-001, ADR-004)."""

from __future__ import annotations

from google.adk.agents import LlmAgent

from control_plane.runtimes.adk_native import DeterministicADKLlm


def create_root_agent() -> LlmAgent:
    """Create the Google ADK Supervisor root_agent with specialist role sub-agents."""
    model = DeterministicADKLlm(
        scripted_calls=[],
        final_payload={"summary": "Control Plane Supervisor ready"},
    )
    developer_agent = LlmAgent(
        name="developer",
        description="Implements code and unit tests inside isolated LocalBranchWorkspace.",
        model=model,
        instruction="Write production and test code strictly through injected workspace tools.",
    )
    qa_agent = LlmAgent(
        name="qa",
        description="Independently validates tests and static analysis.",
        model=model,
        instruction="Run independent verification checks and emit structured findings.",
    )
    reviewer_agent = LlmAgent(
        name="reviewer",
        description="Reviews git diff and QA evidence before approval.",
        model=model,
        instruction="Inspect diff, evidence, and simulated impact before approving.",
    )
    return LlmAgent(
        name="control_plane_supervisor",
        description="Logical single writer of TaskState orchestrating Developer, QA, and Reviewer.",
        model=model,
        instruction="Plan, route, enforce budgets/policies, and transition TaskState deterministically.",
        sub_agents=[developer_agent, qa_agent, reviewer_agent],
    )


root_agent = create_root_agent()
