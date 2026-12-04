"""Pluggable ToolchainAdapter package exports (ADR-019)."""

from control_plane.tools.toolchains.base import (
    ToolchainAdapter,
    ToolchainExecutionOutcome,
    ToolchainRegistry,
)
from control_plane.tools.toolchains.python_adapter import PythonToolchainAdapter
from control_plane.tools.toolchains.typescript_adapter import TypeScriptToolchainAdapter


def build_default_toolchain_registry() -> ToolchainRegistry:
    return ToolchainRegistry(
        [
            PythonToolchainAdapter(),
            TypeScriptToolchainAdapter(),
        ]
    )


__all__ = [
    "PythonToolchainAdapter",
    "ToolchainAdapter",
    "ToolchainExecutionOutcome",
    "ToolchainRegistry",
    "TypeScriptToolchainAdapter",
    "build_default_toolchain_registry",
]
