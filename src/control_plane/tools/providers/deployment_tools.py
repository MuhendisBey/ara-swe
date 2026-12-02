"""Mock Release Deployment ToolProvider supporting SUCCEEDED / FAILED / UNKNOWN / ROLLBACK (I5)."""

from __future__ import annotations

import time
from typing import Any

from control_plane.domain.enums import AgentProfileName, Capability, DeploymentResultStatus
from control_plane.memory.contracts import ProviderHealth
from control_plane.runtimes.contracts import CancelResult
from control_plane.tools.contracts import ToolDefinition, ToolExecutionContext, ToolResult


class ReleaseDeploymentToolProvider:
    """Uncached idempotent deployment provider supporting S9 (UNKNOWN) and S10 (rollback)."""

    def __init__(
        self,
        *,
        initial_version: str = "0.0.9",
        deploy_outcomes: list[DeploymentResultStatus] | None = None,
        version_already_updated_on_unknown: bool = True,
        healthy: bool = True,
    ) -> None:
        self._healthy = healthy
        self.active_version = initial_version
        self.previous_version = initial_version
        self._outcomes = list(deploy_outcomes or [DeploymentResultStatus.SUCCEEDED])
        self._version_already_updated_on_unknown = version_already_updated_on_unknown
        self.deploy_calls: list[dict[str, Any]] = []
        self.verify_calls: list[dict[str, Any]] = []
        self.rollback_calls: list[dict[str, Any]] = []

    def provider_id(self) -> str:
        return "release_deployer"

    def health(self) -> ProviderHealth:
        return ProviderHealth(provider_id=self.provider_id(), healthy=self._healthy)

    def capabilities(self) -> set[Capability]:
        return {Capability.DEPLOYMENT}

    def tool_definitions(self, profile: AgentProfileName) -> list[ToolDefinition]:
        if profile != AgentProfileName.DEPLOYMENT:
            return []
        return [
            ToolDefinition(
                name="deploy_release",
                canonical_name="deploy_release",
                capability=Capability.DEPLOYMENT,
                description="Deploy target artifact version to environment (requires idempotency_key).",
                requires_idempotency_key=True,
                mutating=True,
            ),
            ToolDefinition(
                name="verify_target_version",
                canonical_name="verify_target_version",
                capability=Capability.DEPLOYMENT,
                description="Query currently running version on target environment (never cached).",
                mutating=False,
            ),
            ToolDefinition(
                name="rollback_release",
                canonical_name="rollback_release",
                capability=Capability.DEPLOYMENT,
                description="Rollback target environment to previous known-good version.",
                requires_idempotency_key=True,
                mutating=True,
            ),
        ]

    def execute(
        self,
        tool_name: str,
        typed_input: dict[str, Any],
        context: ToolExecutionContext,
    ) -> ToolResult:
        start = time.monotonic()
        env = typed_input.get("environment", "staging")

        if tool_name == "deploy_release":
            version = str(typed_input["version"])
            self.deploy_calls.append(
                {
                    "version": version,
                    "environment": env,
                    "idempotency_key": context.idempotency_key,
                }
            )
            outcome = (
                self._outcomes.pop(0)
                if len(self._outcomes) > 1
                else (self._outcomes[0] if self._outcomes else DeploymentResultStatus.SUCCEEDED)
            )
            if outcome == DeploymentResultStatus.SUCCEEDED:
                self.previous_version = self.active_version
                self.active_version = version
                return ToolResult(
                    tool=tool_name,
                    status="ok",
                    duration_ms=int((time.monotonic() - start) * 1000),
                    summary=f"Deployed {version} to {env}",
                    structured={"result": outcome.value, "active_version": self.active_version, "environment": env},
                )
            if outcome == DeploymentResultStatus.UNKNOWN:
                if self._version_already_updated_on_unknown:
                    self.previous_version = self.active_version
                    self.active_version = version
                return ToolResult(
                    tool=tool_name,
                    status="error",
                    retryable=True,
                    duration_ms=int((time.monotonic() - start) * 1000),
                    summary=f"Deployment status UNKNOWN for {version} on {env}; verify target version before retry",
                    structured={"result": DeploymentResultStatus.UNKNOWN.value, "environment": env},
                )
            return ToolResult(
                tool=tool_name,
                status="error",
                duration_ms=int((time.monotonic() - start) * 1000),
                summary=f"Deployment FAILED for {version} on {env}",
                structured={"result": DeploymentResultStatus.FAILED.value, "environment": env},
            )

        if tool_name == "verify_target_version":
            self.verify_calls.append({"environment": env, "active_version": self.active_version})
            return ToolResult(
                tool=tool_name,
                status="ok",
                duration_ms=int((time.monotonic() - start) * 1000),
                summary=f"Target {env} is running version {self.active_version}",
                structured={"active_version": self.active_version, "environment": env},
            )

        if tool_name == "rollback_release":
            target_version = str(typed_input.get("target_version") or self.previous_version)
            self.active_version = target_version
            self.rollback_calls.append(
                {"target_version": target_version, "environment": env, "idempotency_key": context.idempotency_key}
            )
            return ToolResult(
                tool=tool_name,
                status="ok",
                duration_ms=int((time.monotonic() - start) * 1000),
                summary=f"Rolled back {env} to {target_version}",
                structured={"result": DeploymentResultStatus.ROLLED_BACK.value, "active_version": self.active_version},
            )

        return ToolResult(
            tool=tool_name,
            status="error",
            summary=f"Unknown deployment tool {tool_name!r}",
        )

    def cancel(self, tool_call_id: str) -> CancelResult:
        return CancelResult(target_id=tool_call_id, cancelled=False, reason="sync deploy stub")
