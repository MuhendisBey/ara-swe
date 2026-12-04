"""Pluggable ToolchainAdapter port and deterministic ToolchainRegistry (ADR-019)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from control_plane.domain.errors import ControlPlaneError
from control_plane.tools.workspace import ExecutionWorkspace


class ToolchainExecutionOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid")

    passed: bool
    exit_code: int = 0
    duration_ms: int = Field(ge=0, default=0)
    summary: str
    raw_output: str
    artifact_name: str
    structured: dict[str, Any] = Field(default_factory=dict)


class ToolchainAdapter(Protocol):
    @property
    def toolchain_id(self) -> str: ...

    def detect(self, workspace: ExecutionWorkspace) -> bool: ...

    def build(self, workspace: ExecutionWorkspace) -> ToolchainExecutionOutcome: ...

    def unit_test(
        self, workspace: ExecutionWorkspace, target: str = "tests"
    ) -> ToolchainExecutionOutcome: ...

    def static_analysis(self, workspace: ExecutionWorkspace) -> ToolchainExecutionOutcome: ...

    def install_dependencies(
        self, workspace: ExecutionWorkspace
    ) -> ToolchainExecutionOutcome: ...


_TOOLCHAIN_ALIASES: dict[str, str] = {
    "tizen": "typescript",
    "ts": "typescript",
    "node": "typescript",
    "py": "python",
}


class ToolchainRegistry:
    """Deterministic toolchain detector and explicit override resolver."""

    def __init__(self, adapters: list[ToolchainAdapter] | None = None) -> None:
        self._adapters: dict[str, ToolchainAdapter] = {}
        for adapter in adapters or []:
            self.register(adapter)

    def register(self, adapter: ToolchainAdapter) -> None:
        self._adapters[adapter.toolchain_id] = adapter

    def available_toolchains(self) -> list[str]:
        return sorted(self._adapters.keys())

    def resolve(
        self,
        workspace: ExecutionWorkspace,
        *,
        explicit_toolchain: str | None = None,
    ) -> ToolchainAdapter:
        if explicit_toolchain is not None:
            normalized = _TOOLCHAIN_ALIASES.get(
                explicit_toolchain.strip().lower(), explicit_toolchain.strip().lower()
            )
            adapter = self._adapters.get(normalized)
            if adapter is None:
                raise ControlPlaneError(
                    f"Unknown toolchain override {explicit_toolchain!r}; available={self.available_toolchains()}",
                    details={
                        "explicit_toolchain": explicit_toolchain,
                        "available": self.available_toolchains(),
                    },
                )
            return adapter

        ws_root = Path(workspace.info().workspace_root).resolve()
        has_python_manifest = (ws_root / "pyproject.toml").is_file() or (
            ws_root / "setup.py"
        ).is_file()
        has_ts_manifest = (ws_root / "tsconfig.json").is_file() or (
            ws_root / "config.xml"
        ).is_file()

        if has_python_manifest and not has_ts_manifest and "python" in self._adapters:
            return self._adapters["python"]

        ts_adapter = self._adapters.get("typescript")
        if ts_adapter is not None and ts_adapter.detect(workspace):
            return ts_adapter

        py_adapter = self._adapters.get("python")
        if py_adapter is not None and py_adapter.detect(workspace):
            return py_adapter

        if py_adapter is not None:
            return py_adapter
        if self._adapters:
            return next(iter(self._adapters.values()))
        raise ControlPlaneError("No ToolchainAdapter registered in ToolchainRegistry")
