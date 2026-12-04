"""Universal Agent-to-Tool MCP Bridge ToolProvider (ADR-009, ADR-020)."""

from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, Protocol

import yaml
from pydantic import BaseModel, ConfigDict, Field

from control_plane.config import CONFIG_DIR
from control_plane.domain.enums import AgentProfileName, Capability
from control_plane.domain.errors import ControlPlaneError
from control_plane.memory.contracts import ProviderHealth
from control_plane.runtimes.contracts import CancelResult
from control_plane.tools.contracts import ToolDefinition, ToolExecutionContext, ToolResult


class McpToolOverride(BaseModel):
    model_config = ConfigDict(extra="forbid")

    canonical_name: str | None = None
    capability: Capability | None = None
    mutating: bool | None = None
    requires_idempotency_key: bool | None = None
    allowed_profiles: list[AgentProfileName] | None = None
    description: str | None = None


class McpServerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    server_id: str = Field(min_length=1)
    enabled: bool = False
    transport: Literal["stdio", "http", "sse", "in_memory"] = "stdio"
    command: list[str] = Field(default_factory=list)
    url: str | None = None
    env: dict[str, str] = Field(default_factory=dict)
    timeout_seconds: int = Field(ge=1, default=30)
    default_capability: Capability = Capability.OBSERVABILITY
    default_mutating: bool = False
    allowed_profiles: list[AgentProfileName] = Field(default_factory=list)
    tool_prefix: str = ""
    tool_overrides: dict[str, McpToolOverride] = Field(default_factory=dict)


class McpTransport(Protocol):
    def ping(self) -> bool: ...

    def list_tools(self) -> list[dict[str, Any]]: ...

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]: ...


class InMemoryMcpTransport:
    """Deterministic in-process MCP stub transport for unit and integration testing."""

    def __init__(self, *, healthy: bool = True) -> None:
        self._healthy = healthy
        self._tools: dict[str, dict[str, Any]] = {}
        self._handlers: dict[str, Callable[[dict[str, Any]], Any]] = {}
        self.call_history: list[tuple[str, dict[str, Any]]] = []

    def set_healthy(self, healthy: bool) -> None:
        self._healthy = healthy

    def register_tool(
        self,
        name: str,
        *,
        description: str = "",
        handler: Callable[[dict[str, Any]], Any] | None = None,
        input_schema: dict[str, Any] | None = None,
    ) -> None:
        self._tools[name] = {
            "name": name,
            "description": description or f"MCP tool {name}",
            "inputSchema": input_schema or {"type": "object", "properties": {}},
        }
        if handler is not None:
            self._handlers[name] = handler

    def ping(self) -> bool:
        return self._healthy

    def list_tools(self) -> list[dict[str, Any]]:
        if not self._healthy:
            raise ControlPlaneError("In-memory MCP transport is unhealthy")
        return list(self._tools.values())

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if not self._healthy:
            raise ControlPlaneError(f"MCP transport unhealthy while calling {name!r}")
        self.call_history.append((name, dict(arguments)))
        handler = self._handlers.get(name)
        if handler is None:
            return {
                "isError": True,
                "content": [{"type": "text", "text": f"Unknown MCP tool {name!r}"}],
            }
        raw = handler(arguments)
        if isinstance(raw, dict) and ("content" in raw or "structuredContent" in raw or "isError" in raw):
            return raw
        text = raw if isinstance(raw, str) else json.dumps(raw, sort_keys=True)
        structured = raw if isinstance(raw, dict) else {"output": text}
        return {
            "isError": False,
            "content": [{"type": "text", "text": text}],
            "structuredContent": structured,
        }


class StdioMcpTransport:
    """Standard-library JSON-RPC 2.0 over stdio transport for external MCP servers (shell=False)."""

    def __init__(
        self,
        command: list[str],
        *,
        env: dict[str, str] | None = None,
        timeout_seconds: int = 30,
    ) -> None:
        if not command:
            raise ControlPlaneError("StdioMcpTransport requires a non-empty command argv list")
        self._command = list(command)
        self._env = dict(env or {})
        self._timeout = timeout_seconds

    def _rpc_roundtrip(self, requests: list[dict[str, Any]], *, target_id: int) -> dict[str, Any]:
        env = os.environ.copy()
        env.update(self._env)
        stdin_payload = "\n".join(json.dumps(req) for req in requests) + "\n"
        try:
            proc = subprocess.run(
                self._command,
                input=stdin_payload,
                env=env,
                shell=False,
                capture_output=True,
                text=True,
                timeout=self._timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ControlPlaneError(f"MCP stdio execution failed for {self._command!r}: {exc}") from exc

        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(msg, dict) and msg.get("id") == target_id:
                if "error" in msg and msg["error"] is not None:
                    raise ControlPlaneError(f"MCP JSON-RPC error: {msg['error']}")
                return dict(msg.get("result") or {})
        raise ControlPlaneError(
            f"MCP stdio server {self._command!r} produced no JSON-RPC response for id={target_id}: {proc.stderr[:500]}"
        )

    def _init_messages(self) -> list[dict[str, Any]]:
        return [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "sw-engineering-control-plane", "version": "1.1.0"},
                },
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
        ]

    def ping(self) -> bool:
        try:
            self._rpc_roundtrip(self._init_messages(), target_id=1)
            return True
        except ControlPlaneError:
            return False

    def list_tools(self) -> list[dict[str, Any]]:
        reqs = [
            *self._init_messages(),
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        ]
        res = self._rpc_roundtrip(reqs, target_id=2)
        return list(res.get("tools", []))

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        reqs = [
            *self._init_messages(),
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
        ]
        return self._rpc_roundtrip(reqs, target_id=2)


class HttpMcpTransport:
    """Standard-library JSON-RPC 2.0 over HTTP/SSE endpoint transport."""

    def __init__(self, url: str, *, timeout_seconds: int = 30) -> None:
        if not url:
            raise ControlPlaneError("HttpMcpTransport requires a non-empty url")
        self._url = url
        self._timeout = timeout_seconds

    def _post(self, method: str, params: dict[str, Any], *, req_id: int = 1) -> dict[str, Any]:
        body = json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}).encode("utf-8")
        req = urllib.request.Request(
            self._url,
            data=body,
            method="POST",
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise ControlPlaneError(f"MCP HTTP request failed for {self._url}: {exc}") from exc
        if isinstance(payload, dict) and payload.get("error"):
            raise ControlPlaneError(f"MCP HTTP JSON-RPC error: {payload['error']}")
        return dict(payload.get("result") or {}) if isinstance(payload, dict) else {}

    def ping(self) -> bool:
        try:
            self._post(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "sw-engineering-control-plane", "version": "1.1.0"},
                },
            )
            return True
        except ControlPlaneError:
            return False

    def list_tools(self) -> list[dict[str, Any]]:
        return list(self._post("tools/list", {}).get("tools", []))

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return self._post("tools/call", {"name": name, "arguments": arguments})


def _make_transport(config: McpServerConfig) -> McpTransport:
    if config.transport == "in_memory":
        return InMemoryMcpTransport(healthy=config.enabled)
    if config.transport == "stdio":
        return StdioMcpTransport(
            config.command,
            env=config.env,
            timeout_seconds=config.timeout_seconds,
        )
    return HttpMcpTransport(config.url or "", timeout_seconds=config.timeout_seconds)


class McpToolProvider:
    """Generic Agent-to-Tool MCP bridge exposing discovered MCP server tools through ToolRegistry (ADR-009, ADR-020)."""

    def __init__(
        self,
        config: McpServerConfig,
        *,
        transport: McpTransport | None = None,
    ) -> None:
        self._config = config
        self._transport = transport or _make_transport(config)
        self._cached_tools: list[dict[str, Any]] | None = None

    def provider_id(self) -> str:
        return f"mcp:{self._config.server_id}"

    def health(self) -> ProviderHealth:
        if not self._config.enabled:
            return ProviderHealth(
                provider_id=self.provider_id(),
                healthy=False,
                message="MCP server disabled in configuration",
            )
        healthy = self._transport.ping()
        return ProviderHealth(
            provider_id=self.provider_id(),
            healthy=healthy,
            message="ok" if healthy else "MCP transport ping failed",
        )

    def _discover_tools(self) -> list[dict[str, Any]]:
        if not self._config.enabled:
            return []
        if self._cached_tools is None:
            self._cached_tools = self._transport.list_tools()
        return self._cached_tools

    def capabilities(self) -> set[Capability]:
        if not self._config.enabled:
            return set()
        caps = {self._config.default_capability}
        for raw_tool in self._discover_tools():
            override = self._config.tool_overrides.get(str(raw_tool.get("name", "")))
            if override and override.capability is not None:
                caps.add(override.capability)
        return caps

    def tool_definitions(self, profile: AgentProfileName) -> list[ToolDefinition]:
        if not self._config.enabled:
            return []
        defs: list[ToolDefinition] = []
        for raw in self._discover_tools():
            raw_name = str(raw["name"])
            override = self._config.tool_overrides.get(raw_name)
            allowed = (
                override.allowed_profiles
                if override and override.allowed_profiles is not None
                else self._config.allowed_profiles
            )
            if allowed and profile not in allowed:
                continue
            canonical = (
                override.canonical_name
                if override and override.canonical_name
                else f"{self._config.tool_prefix}{raw_name}"
            )
            cap = (
                override.capability
                if override and override.capability is not None
                else self._config.default_capability
            )
            mutating = (
                override.mutating
                if override and override.mutating is not None
                else self._config.default_mutating
            )
            req_idem = (
                override.requires_idempotency_key
                if override and override.requires_idempotency_key is not None
                else mutating
            )
            desc = (
                override.description
                if override and override.description
                else str(raw.get("description") or f"MCP tool {raw_name} ({self._config.server_id})")
            )
            defs.append(
                ToolDefinition(
                    name=raw_name,
                    canonical_name=canonical,
                    capability=cap,
                    description=desc,
                    requires_idempotency_key=req_idem,
                    mutating=mutating,
                )
            )
        return defs

    def execute(
        self,
        tool_name: str,
        typed_input: dict[str, Any],
        context: ToolExecutionContext,
    ) -> ToolResult:
        start = time.monotonic()
        raw = self._transport.call_tool(tool_name, typed_input)
        duration_ms = int((time.monotonic() - start) * 1000)

        is_error = bool(raw.get("isError", False))
        content_items = raw.get("content") or []
        text_chunks = [
            str(item.get("text", ""))
            for item in content_items
            if isinstance(item, dict) and "text" in item
        ]
        combined_text = "\n".join(text_chunks)
        structured_payload: dict[str, Any] = {
            "mcp_server": self._config.server_id,
            "passed": not is_error,
        }
        if isinstance(raw.get("structuredContent"), dict):
            structured_payload.update(raw["structuredContent"])
        if combined_text and "output" not in structured_payload:
            structured_payload["output"] = combined_text

        summary_preview = combined_text[:160] if combined_text else f"MCP tool {tool_name}"
        return ToolResult(
            tool=tool_name,
            status="error" if is_error else "ok",
            exit_code=1 if is_error else 0,
            duration_ms=duration_ms,
            summary=summary_preview,
            structured=structured_payload,
        )

    def cancel(self, tool_call_id: str) -> CancelResult:
        return CancelResult(
            target_id=tool_call_id,
            cancelled=False,
            reason="MCP tool invocation completed synchronously",
        )


def load_mcp_server_configs(path: str | Path | None = None) -> list[McpServerConfig]:
    target = Path(path) if path is not None else (CONFIG_DIR / "mcp_servers.yaml")
    if not target.is_file():
        return []
    raw = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    servers = raw.get("servers", [])
    return [McpServerConfig.model_validate(item) for item in servers]


def build_configured_mcp_providers(
    path: str | Path | None = None,
    *,
    transport_overrides: dict[str, McpTransport] | None = None,
    include_disabled: bool = False,
) -> list[McpToolProvider]:
    overrides = transport_overrides or {}
    providers: list[McpToolProvider] = []
    for cfg in load_mcp_server_configs(path):
        if not cfg.enabled and not include_disabled:
            continue
        providers.append(
            McpToolProvider(cfg, transport=overrides.get(cfg.server_id))
        )
    return providers
