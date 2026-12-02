"""Programmatic external WorkerRuntime adapters (ADR-005)."""

from control_plane.runtimes.adapters.antigravity import AntigravityRuntime
from control_plane.runtimes.adapters.base_programmatic import ProgrammaticAdapterBase
from control_plane.runtimes.adapters.claude_code import ClaudeCodeRuntime
from control_plane.runtimes.adapters.codex import CodexRuntime
from control_plane.runtimes.adapters.copilot import CopilotRuntime

__all__ = [
    "AntigravityRuntime",
    "ClaudeCodeRuntime",
    "CodexRuntime",
    "CopilotRuntime",
    "ProgrammaticAdapterBase",
]
