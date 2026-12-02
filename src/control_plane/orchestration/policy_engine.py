"""Hard Ceiling Policy Engine combining YAML policies with Neo4j additive rules (ADR-015)."""

from __future__ import annotations

from typing import Any

from control_plane.config import load_runtime_policies, load_tool_policies
from control_plane.domain.enums import Capability
from control_plane.domain.errors import PolicyViolationError
from control_plane.tools.policy import Neo4jPolicyRule, ToolPolicyEngine


class PolicyEngine:
    """Enforces Hard Platform Policy (YAML) > Owner-Approved Binding Policy (Neo4j) > Local Rule (Neo4j)."""

    def __init__(
        self,
        *,
        runtime_policy: dict[str, Any] | None = None,
        tool_policy: dict[str, Any] | None = None,
    ) -> None:
        self._runtime_policy = (runtime_policy or load_runtime_policies()).get("hard_ceiling", {})
        self._tool_policy_engine = ToolPolicyEngine(tool_policy or load_tool_policies())

    @property
    def tool_policy(self) -> ToolPolicyEngine:
        return self._tool_policy_engine

    def effective_denied_capabilities(
        self,
        neo4j_policies: list[Neo4jPolicyRule] | None = None,
    ) -> set[Capability]:
        return self._tool_policy_engine.resolve_denied_capabilities(neo4j_policies)

    def validate_runtime_budget_override(
        self,
        *,
        requested_max_depth: int | None = None,
        requested_max_review_iterations: int | None = None,
    ) -> None:
        ceiling_depth = int(self._runtime_policy.get("max_depth", 2))
        ceiling_reviews = int(self._runtime_policy.get("max_review_fix_iterations", 3))
        if requested_max_depth is not None and requested_max_depth > ceiling_depth:
            raise PolicyViolationError(
                f"Cannot exceed YAML hard ceiling max_depth={ceiling_depth}"
            )
        if (
            requested_max_review_iterations is not None
            and requested_max_review_iterations > ceiling_reviews
        ):
            raise PolicyViolationError(
                f"Cannot exceed YAML hard ceiling max_review_fix_iterations={ceiling_reviews}"
            )
