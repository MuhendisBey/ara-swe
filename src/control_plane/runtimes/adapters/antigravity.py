"""Programmatic Antigravity SDK Runtime Adapter (ADR-005)."""

from __future__ import annotations

import importlib.util

from control_plane.domain.enums import Capability
from control_plane.runtimes.adapters.base_programmatic import ProgrammaticAdapterBase
from control_plane.runtimes.session_metadata import RuntimeSessionRegistry
from control_plane.tools.registry import ToolRegistry


class AntigravityRuntime(ProgrammaticAdapterBase):
    """Programmatic Antigravity runtime via google-antigravity SDK surface."""

    def __init__(
        self,
        *,
        tool_registry: ToolRegistry | None = None,
        session_registry: RuntimeSessionRegistry | None = None,
        sdk_available: bool | None = None,
        native_capabilities: set[Capability] | None = None,
        **kwargs,
    ) -> None:
        if sdk_available is None:
            sdk_available = importlib.util.find_spec("google.antigravity") is not None
        super().__init__(
            rt_id="antigravity",
            tool_registry=tool_registry,
            session_registry=session_registry,
            healthy=sdk_available,
            is_programmatic=True,
            reason="ok" if sdk_available else "google-antigravity SDK not installed",
            native_capabilities=native_capabilities,
            **kwargs,
        )
