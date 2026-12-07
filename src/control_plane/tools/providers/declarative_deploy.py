"""Declarative Niche-CLI Deployment ToolProvider driven by <workspace>/deploy/targets.yaml (ADR-020)."""

from __future__ import annotations

import re
import subprocess
import time
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.domain.artifacts import ArtifactRef
from control_plane.domain.bindings import LocalBindingManifest
from control_plane.domain.enums import AgentProfileName, Capability, DeploymentResultStatus
from control_plane.domain.errors import BindingValidationError, ControlPlaneError
from control_plane.memory.contracts import ProviderHealth
from control_plane.runtimes.contracts import CancelResult
from control_plane.tools.contracts import ToolDefinition, ToolExecutionContext, ToolResult
from control_plane.tools.workspace import ExecutionWorkspace

_PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class DeployCommandSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    argv: list[str] | None = None
    command: list[str] | None = None
    commands: list[list[str]] = Field(default_factory=list)
    version_regex: str | None = None

    @model_validator(mode="after")
    def _normalize_commands(self) -> DeployCommandSpec:
        single = self.argv or self.command
        if single and not self.commands:
            self.commands = [list(single)]
        if not self.commands or any(not cmd for cmd in self.commands):
            raise ValueError("DeployCommandSpec requires either non-empty 'argv'/'command' or 'commands'")
        return self


class DeployTargetConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: str = ""
    required_bindings: list[str] = Field(default_factory=list)
    ambiguous_exit_codes: list[int] = Field(default_factory=lambda: [124, 255])
    timeout_seconds: int = Field(ge=1, default=120)
    healthcheck_url: str | None = None
    deploy: DeployCommandSpec
    verify_version: DeployCommandSpec
    rollback: DeployCommandSpec


class DeployTargetsFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: str = "1.0"
    targets: dict[str, DeployTargetConfig] = Field(default_factory=dict)


class DeclarativeDeployProvider:
    """Generic Capability.DEPLOYMENT provider reading safe argv contracts from <workspace>/deploy/targets.yaml."""

    def __init__(
        self,
        workspace: ExecutionWorkspace,
        *,
        binding_manifest: LocalBindingManifest | dict[str, str] | None = None,
        artifact_store: MinioArtifactStore | None = None,
        targets_rel_path: str = "deploy/targets.yaml",
        healthy: bool = True,
    ) -> None:
        self._workspace = workspace
        self._artifacts = artifact_store
        self._targets_rel_path = targets_rel_path
        self._healthy = healthy
        if isinstance(binding_manifest, LocalBindingManifest):
            self._bindings = binding_manifest.parameter_map()
        elif isinstance(binding_manifest, dict):
            self._bindings = {str(k): str(v) for k, v in binding_manifest.items()}
        else:
            self._bindings = {}

    def provider_id(self) -> str:
        return "declarative_deployer"

    def health(self) -> ProviderHealth:
        targets_path = self._workspace.resolve_path(self._targets_rel_path)
        if not self._healthy:
            return ProviderHealth(provider_id=self.provider_id(), healthy=False, message="marked unhealthy")
        if not targets_path.is_file():
            return ProviderHealth(
                provider_id=self.provider_id(),
                healthy=False,
                message=f"Missing {self._targets_rel_path}",
            )
        return ProviderHealth(provider_id=self.provider_id(), healthy=True)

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
                description="Execute declarative target deployment commands from deploy/targets.yaml (requires idempotency_key).",
                requires_idempotency_key=True,
                mutating=True,
            ),
            ToolDefinition(
                name="verify_target_version",
                canonical_name="verify_target_version",
                capability=Capability.DEPLOYMENT,
                description="Query active deployed version from deploy/targets.yaml verify_version (never cached).",
                mutating=False,
            ),
            ToolDefinition(
                name="rollback_release",
                canonical_name="rollback_release",
                capability=Capability.DEPLOYMENT,
                description="Execute declarative rollback commands from deploy/targets.yaml (requires idempotency_key).",
                requires_idempotency_key=True,
                mutating=True,
            ),
        ]

    def _load_target(self, environment: str) -> DeployTargetConfig:
        raw_text = self._workspace.read_text(self._targets_rel_path)
        parsed = DeployTargetsFile.model_validate(yaml.safe_load(raw_text) or {})
        target = parsed.targets.get(environment)
        if target is None:
            raise ControlPlaneError(
                f"Environment {environment!r} not declared in {self._targets_rel_path}; available={sorted(parsed.targets.keys())}",
                details={"environment": environment, "available": sorted(parsed.targets.keys())},
            )
        return target

    def resolve_healthcheck_url(
        self,
        environment: str,
        runtime_vars: dict[str, str] | None = None,
    ) -> str | None:
        """Resolve target healthcheck_url placeholders from validated bindings, or return None."""
        target = self._load_target(environment)
        if not target.healthcheck_url:
            return None
        merged_vars = {**self._bindings, **(runtime_vars or {})}
        unresolved: list[str] = []

        def _replace(match: re.Match[str]) -> str:
            var_name = match.group(1)
            if var_name not in merged_vars or not str(merged_vars[var_name]).strip():
                unresolved.append(var_name)
                return match.group(0)
            return str(merged_vars[var_name])

        resolved = _PLACEHOLDER_RE.sub(_replace, target.healthcheck_url)
        if unresolved or _PLACEHOLDER_RE.search(resolved):
            raise BindingValidationError(
                f"Unresolved placeholder(s) {unresolved or _PLACEHOLDER_RE.findall(resolved)} in healthcheck_url",
                details={"unresolved": unresolved, "environment": environment},
            )
        return resolved

    def _resolve_commands(
        self,
        *,
        target: DeployTargetConfig,
        spec: DeployCommandSpec,
        runtime_vars: dict[str, str],
    ) -> list[list[str]]:
        merged_vars = {**self._bindings, **runtime_vars}
        missing_required = [
            key
            for key in target.required_bindings
            if key not in merged_vars or not str(merged_vars[key]).strip()
        ]
        if missing_required:
            raise BindingValidationError(
                f"Missing required deploy bindings: {missing_required}",
                details={"missing_bindings": missing_required},
            )

        for key, value in merged_vars.items():
            if any(ch in value for ch in ("\n", "\r", "\x00")):
                raise BindingValidationError(
                    f"Binding {key!r} contains unsafe control characters",
                    details={"binding": key},
                )

        resolved_cmds: list[list[str]] = []
        for raw_argv in spec.commands:
            resolved_argv: list[str] = []
            for token in raw_argv:
                unresolved: list[str] = []

                def _replace(match: re.Match[str], unresolved_ref: list[str] = unresolved) -> str:
                    var_name = match.group(1)
                    if var_name not in merged_vars or not str(merged_vars[var_name]).strip():
                        unresolved_ref.append(var_name)
                        return match.group(0)
                    return str(merged_vars[var_name])

                substituted = _PLACEHOLDER_RE.sub(_replace, token)
                if unresolved or _PLACEHOLDER_RE.search(substituted):
                    raise BindingValidationError(
                        f"Unresolved placeholder(s) {unresolved or _PLACEHOLDER_RE.findall(substituted)} in command token {token!r}",
                        details={"unresolved": unresolved, "token": token},
                    )
                resolved_argv.append(substituted)
            resolved_cmds.append(resolved_argv)
        return resolved_cmds

    def _store_log(
        self,
        *,
        context: ToolExecutionContext,
        name: str,
        raw_log: str,
        summary: str,
    ) -> list[ArtifactRef]:
        if self._artifacts is None:
            return []
        return [
            self._artifacts.put_artifact(
                task_id=context.task_id,
                name=name,
                content=raw_log,
                summary=summary,
            )
        ]

    @staticmethod
    def _extract_version(stdout: str, version_regex: str | None) -> str:
        if version_regex:
            match = re.search(version_regex, stdout, re.MULTILINE)
            if match:
                return (match.group(1) if match.lastindex else match.group(0)).strip()
            return ""
        lines = [ln.strip() for ln in stdout.splitlines() if ln.strip()]
        return lines[-1] if lines else ""

    def execute(
        self,
        tool_name: str,
        typed_input: dict[str, Any],
        context: ToolExecutionContext,
    ) -> ToolResult:
        start = time.monotonic()
        env = str(typed_input.get("environment", "staging"))
        target = self._load_target(env)
        ws_root = self._workspace.info().workspace_root

        if tool_name == "deploy_release":
            version = str(typed_input["version"])
            resolved_cmds = self._resolve_commands(
                target=target,
                spec=target.deploy,
                runtime_vars={
                    "ARTIFACT_VERSION": version,
                    "ENVIRONMENT": env,
                    "WORKSPACE_ROOT": ws_root,
                },
            )
            logs: list[str] = []
            for argv in resolved_cmds:
                try:
                    res = self._workspace.run_argv(
                        argv,
                        timeout_seconds=target.timeout_seconds,
                        env_overrides={"CI": "true"},
                    )
                except subprocess.TimeoutExpired as exc:
                    logs.append(f"$ {' '.join(argv)}\nTIMEOUT after {target.timeout_seconds}s: {exc}")
                    artifacts = self._store_log(
                        context=context,
                        name=f"deploy_{env}.log",
                        raw_log="\n".join(logs) + "\n",
                        summary=f"Deploy {version} to {env} timed out -> UNKNOWN",
                    )
                    return ToolResult(
                        tool=tool_name,
                        status="error",
                        retryable=True,
                        duration_ms=int((time.monotonic() - start) * 1000),
                        summary=f"Deployment timed out for {version} on {env}; verify target version before retry",
                        structured={"result": DeploymentResultStatus.UNKNOWN.value, "environment": env},
                        artifact_refs=artifacts,
                    )

                logs.append(f"$ {res.command}\nEXIT={res.exit_code}\n{res.stdout}\n{res.stderr}".strip())
                if res.exit_code in target.ambiguous_exit_codes:
                    artifacts = self._store_log(
                        context=context,
                        name=f"deploy_{env}.log",
                        raw_log="\n".join(logs) + "\n",
                        summary=f"Deploy {version} to {env} exited with ambiguous code {res.exit_code}",
                    )
                    return ToolResult(
                        tool=tool_name,
                        status="error",
                        exit_code=res.exit_code,
                        retryable=True,
                        duration_ms=int((time.monotonic() - start) * 1000),
                        summary=f"Deployment status UNKNOWN (exit={res.exit_code}) for {version} on {env}",
                        structured={"result": DeploymentResultStatus.UNKNOWN.value, "environment": env},
                        artifact_refs=artifacts,
                    )
                if res.exit_code != 0:
                    artifacts = self._store_log(
                        context=context,
                        name=f"deploy_{env}.log",
                        raw_log="\n".join(logs) + "\n",
                        summary=f"Deploy {version} to {env} failed (exit={res.exit_code})",
                    )
                    return ToolResult(
                        tool=tool_name,
                        status="error",
                        exit_code=res.exit_code,
                        duration_ms=int((time.monotonic() - start) * 1000),
                        summary=f"Deployment FAILED (exit={res.exit_code}) for {version} on {env}",
                        structured={
                            "result": DeploymentResultStatus.FAILED.value,
                            "environment": env,
                            "stderr": res.stderr[:2000],
                        },
                        artifact_refs=artifacts,
                    )

            artifacts = self._store_log(
                context=context,
                name=f"deploy_{env}.log",
                raw_log="\n".join(logs) + "\n",
                summary=f"Deployed {version} cleanly to {env}",
            )
            return ToolResult(
                tool=tool_name,
                status="ok",
                exit_code=0,
                duration_ms=int((time.monotonic() - start) * 1000),
                summary=f"Deployed {version} cleanly to {env}",
                structured={
                    "result": DeploymentResultStatus.SUCCEEDED.value,
                    "active_version": version,
                    "environment": env,
                },
                artifact_refs=artifacts,
            )

        if tool_name == "verify_target_version":
            resolved_cmds = self._resolve_commands(
                target=target,
                spec=target.verify_version,
                runtime_vars={"ENVIRONMENT": env, "WORKSPACE_ROOT": ws_root},
            )
            logs = []
            combined_stdout = ""
            exit_code = 0
            for argv in resolved_cmds:
                res = self._workspace.run_argv(
                    argv,
                    timeout_seconds=target.timeout_seconds,
                    env_overrides={"CI": "true"},
                )
                logs.append(f"$ {res.command}\nEXIT={res.exit_code}\n{res.stdout}\n{res.stderr}".strip())
                combined_stdout += res.stdout + "\n"
                if res.exit_code != 0:
                    exit_code = res.exit_code
                    break
            active_ver = self._extract_version(combined_stdout, target.verify_version.version_regex)
            artifacts = self._store_log(
                context=context,
                name=f"verify_version_{env}.log",
                raw_log="\n".join(logs) + "\n",
                summary=f"Target {env} active_version={active_ver or 'unknown'}",
            )
            passed = exit_code == 0 and bool(active_ver)
            return ToolResult(
                tool=tool_name,
                status="ok" if passed else "error",
                exit_code=exit_code,
                duration_ms=int((time.monotonic() - start) * 1000),
                summary=f"Target {env} running version {active_ver or 'unknown'}",
                structured={"active_version": active_ver, "environment": env},
                artifact_refs=artifacts,
            )

        if tool_name == "rollback_release":
            target_version = str(typed_input.get("target_version") or "previous")
            resolved_cmds = self._resolve_commands(
                target=target,
                spec=target.rollback,
                runtime_vars={
                    "TARGET_VERSION": target_version,
                    "ENVIRONMENT": env,
                    "WORKSPACE_ROOT": ws_root,
                },
            )
            logs = []
            exit_code = 0
            for argv in resolved_cmds:
                res = self._workspace.run_argv(
                    argv,
                    timeout_seconds=target.timeout_seconds,
                    env_overrides={"CI": "true"},
                )
                logs.append(f"$ {res.command}\nEXIT={res.exit_code}\n{res.stdout}\n{res.stderr}".strip())
                if res.exit_code != 0:
                    exit_code = res.exit_code
                    break
            artifacts = self._store_log(
                context=context,
                name=f"rollback_{env}.log",
                raw_log="\n".join(logs) + "\n",
                summary=f"Rollback {env} to {target_version} exit={exit_code}",
            )
            passed = exit_code == 0
            return ToolResult(
                tool=tool_name,
                status="ok" if passed else "error",
                exit_code=exit_code,
                duration_ms=int((time.monotonic() - start) * 1000),
                summary=f"Rolled back {env} to {target_version}" if passed else f"Rollback failed on {env}",
                structured={
                    "result": (
                        DeploymentResultStatus.ROLLED_BACK.value
                        if passed
                        else DeploymentResultStatus.FAILED.value
                    ),
                    "active_version": target_version,
                    "environment": env,
                },
                artifact_refs=artifacts,
            )

        return ToolResult(
            tool=tool_name,
            status="error",
            summary=f"Unknown deployment tool {tool_name!r} for {self.provider_id()}",
        )

    def cancel(self, tool_call_id: str) -> CancelResult:
        return CancelResult(
            target_id=tool_call_id,
            cancelled=False,
            reason="declarative deploy step completed synchronously",
        )
