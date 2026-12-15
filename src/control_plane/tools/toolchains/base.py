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
    "rs": "rust",
    "cargo": "rust",
    "c++": "cpp",
    "cxx": "cpp",
    "cmake": "cpp",
    "sh": "bash",
    "shell": "bash",
    "pl": "perl",
}

_DETECTION_PRECEDENCE: tuple[str, ...] = (
    "typescript",
    "python",
    "rust",
    "cpp",
    "c",
    "perl",
    "bash",
)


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
        has_package_json = (ws_root / "package.json").is_file()
        has_rust_manifest = (ws_root / "Cargo.toml").is_file()
        has_cmake_manifest = (ws_root / "CMakeLists.txt").is_file()
        has_perl_manifest = any(
            (ws_root / name).is_file()
            for name in ("cpanfile", "Makefile.PL", "Build.PL")
        )

        # 1. Root manifest precedence (prevents helper scripts like scripts/*.sh from hijacking repo detection)
        if has_python_manifest and not has_ts_manifest and "python" in self._adapters:
            return self._adapters["python"]

        if has_ts_manifest and "typescript" in self._adapters:
            return self._adapters["typescript"]

        if (
            has_package_json
            and not (has_rust_manifest or has_cmake_manifest or has_perl_manifest)
            and "typescript" in self._adapters
        ):
            return self._adapters["typescript"]

        if has_rust_manifest and "rust" in self._adapters:
            return self._adapters["rust"]

        if has_cmake_manifest:
            files = workspace.list_files(".")
            has_cpp_files = any(
                f.endswith((".cpp", ".cc", ".cxx", ".hpp", ".hh", ".hxx"))
                for f in files
            )
            has_c_files = any(f.endswith(".c") for f in files)
            if has_c_files and not has_cpp_files and "c" in self._adapters:
                return self._adapters["c"]
            if "cpp" in self._adapters:
                return self._adapters["cpp"]
            if "c" in self._adapters:
                return self._adapters["c"]

        if has_perl_manifest and "perl" in self._adapters:
            return self._adapters["perl"]

        # 2. Extension / adapter detect() precedence
        checked: set[str] = set()
        for tc_id in _DETECTION_PRECEDENCE:
            adapter = self._adapters.get(tc_id)
            if adapter is not None:
                checked.add(tc_id)
                if adapter.detect(workspace):
                    return adapter

        for tc_id, adapter in self._adapters.items():
            if tc_id not in checked and adapter.detect(workspace):
                return adapter

        # 3. Empty/greenfield fallback
        py_adapter = self._adapters.get("python")
        if py_adapter is not None:
            return py_adapter
        if self._adapters:
            return next(iter(self._adapters.values()))
        raise ControlPlaneError("No ToolchainAdapter registered in ToolchainRegistry")
