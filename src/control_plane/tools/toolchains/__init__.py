"""Pluggable ToolchainAdapter package exports (ADR-019)."""

from control_plane.tools.toolchains.base import (
    ToolchainAdapter,
    ToolchainExecutionOutcome,
    ToolchainRegistry,
)
from control_plane.tools.toolchains.bash_adapter import BashToolchainAdapter
from control_plane.tools.toolchains.c_cpp_adapter import (
    CppToolchainAdapter,
    CToolchainAdapter,
)
from control_plane.tools.toolchains.docker_runner import (
    NON_INTERACTIVE_ENV,
    is_docker_active,
    resolve_docker_mode,
    wrap_docker_argv,
)
from control_plane.tools.toolchains.perl_adapter import PerlToolchainAdapter
from control_plane.tools.toolchains.python_adapter import PythonToolchainAdapter
from control_plane.tools.toolchains.rust_adapter import RustToolchainAdapter
from control_plane.tools.toolchains.typescript_adapter import TypeScriptToolchainAdapter


def build_default_toolchain_registry() -> ToolchainRegistry:
    return ToolchainRegistry(
        [
            PythonToolchainAdapter(),
            TypeScriptToolchainAdapter(),
            RustToolchainAdapter(),
            CToolchainAdapter(),
            CppToolchainAdapter(),
            BashToolchainAdapter(),
            PerlToolchainAdapter(),
        ]
    )


__all__ = [
    "NON_INTERACTIVE_ENV",
    "BashToolchainAdapter",
    "CToolchainAdapter",
    "CppToolchainAdapter",
    "PerlToolchainAdapter",
    "PythonToolchainAdapter",
    "RustToolchainAdapter",
    "ToolchainAdapter",
    "ToolchainExecutionOutcome",
    "ToolchainRegistry",
    "TypeScriptToolchainAdapter",
    "build_default_toolchain_registry",
    "is_docker_active",
    "resolve_docker_mode",
    "wrap_docker_argv",
]
