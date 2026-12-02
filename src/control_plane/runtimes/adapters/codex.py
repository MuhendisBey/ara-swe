"""Programmatic Codex CLI/SDK Runtime Adapter (ADR-005)."""

from __future__ import annotations

import shutil

from control_plane.domain.enums import Capability
from control_plane.runtimes.adapters.base_programmatic import ProgrammaticAdapterBase
from control_plane.runtimes.session_metadata import RuntimeSessionRegistry
from control_plane.tools.registry import ToolRegistry


class CodexRuntime(ProgrammaticAdapterBase):
    def __init__(
        self,
        *,
        tool_registry: ToolRegistry | None = None,
        session_registry: RuntimeSessionRegistry | None = None,
        cli_available: bool | None = None,
        native_capabilities: set[Capability] | None = None,
        **kwargs,
    ) -> None:
        if cli_available is None:
            cli_available = shutil.which("codex") is not None
        super().__init__(
            rt_id="codex",
            tool_registry=tool_registry,
            session_registry=session_registry,
            healthy=cli_available,
            is_programmatic=True,
            reason="ok" if cli_available else "codex CLI unavailable",
            native_capabilities=native_capabilities,
            **kwargs,
        )
