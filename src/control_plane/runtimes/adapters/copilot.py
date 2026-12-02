"""Programmatic GitHub Copilot Runtime Adapter (ADR-005: rejects VS Code-only surface)."""

from __future__ import annotations

from control_plane.domain.enums import Capability
from control_plane.runtimes.adapters.base_programmatic import ProgrammaticAdapterBase
from control_plane.runtimes.session_metadata import RuntimeSessionRegistry
from control_plane.tools.registry import ToolRegistry


class CopilotRuntime(ProgrammaticAdapterBase):
    """GitHub Copilot programmatic SDK/CLI adapter (never automates VS Code GUI extension)."""

    def __init__(
        self,
        *,
        tool_registry: ToolRegistry | None = None,
        session_registry: RuntimeSessionRegistry | None = None,
        sdk_or_cli_available: bool = False,
        vscode_extension_only: bool = True,
        native_capabilities: set[Capability] | None = None,
        **kwargs,
    ) -> None:
        is_prog = bool(sdk_or_cli_available)
        healthy = bool(sdk_or_cli_available)
        if not sdk_or_cli_available and vscode_extension_only:
            reason = "VS Code Copilot extension only; programmatic SDK/CLI unavailable (S11/A3)"
        elif not sdk_or_cli_available:
            reason = "Copilot SDK/CLI unavailable"
        else:
            reason = "ok"

        super().__init__(
            rt_id="copilot",
            tool_registry=tool_registry,
            session_registry=session_registry,
            healthy=healthy,
            is_programmatic=is_prog,
            reason=reason,
            native_capabilities=native_capabilities,
            **kwargs,
        )
