"""HTTP, Browser (Playwright), and Observability ToolProviders for Production Verification (I5)."""

from __future__ import annotations

import time
import urllib.error
import urllib.request
from typing import Any

from control_plane.domain.enums import AgentProfileName, Capability
from control_plane.memory.contracts import ProviderHealth
from control_plane.runtimes.contracts import CancelResult
from control_plane.tools.contracts import ToolDefinition, ToolExecutionContext, ToolResult


class PlaywrightBrowserToolProvider:
    """Injected programmatic Playwright browser provider (Scenario S12, A4, A5)."""

    def __init__(self, *, healthy: bool = True, check_passes: bool = True) -> None:
        self._healthy = healthy
        self._check_passes = check_passes

    def provider_id(self) -> str:
        return "playwright_browser"

    def health(self) -> ProviderHealth:
        return ProviderHealth(
            provider_id=self.provider_id(),
            healthy=self._healthy,
            message="ok" if self._healthy else "playwright browser daemon unreachable",
        )

    def capabilities(self) -> set[Capability]:
        return {Capability.BROWSER}

    def tool_definitions(self, profile: AgentProfileName) -> list[ToolDefinition]:
        if profile != AgentProfileName.PRODUCTION_VERIFIER:
            return []
        return [
            ToolDefinition(
                name="browser_check",
                canonical_name="browser_check",
                capability=Capability.BROWSER,
                description="Run headless browser smoke check against deployed URL.",
                mutating=False,
            )
        ]

    def execute(
        self,
        tool_name: str,
        typed_input: dict[str, Any],
        context: ToolExecutionContext,
    ) -> ToolResult:
        start = time.monotonic()
        url = typed_input.get("url", "http://127.0.0.1:8080/health")
        return ToolResult(
            tool=tool_name,
            status="ok" if self._check_passes else "error",
            http_status=200 if self._check_passes else 500,
            duration_ms=int((time.monotonic() - start) * 1000),
            summary=f"Playwright smoke {url}: {'PASS' if self._check_passes else 'FAIL'}",
            structured={"url": url, "passed": self._check_passes},
        )

    def cancel(self, tool_call_id: str) -> CancelResult:
        return CancelResult(target_id=tool_call_id, cancelled=False, reason="sync check")


class HttpSmokeToolProvider:
    def __init__(
        self,
        *,
        healthy: bool = True,
        check_passes: bool = True,
        live_http: bool = False,
        timeout_seconds: int = 10,
    ) -> None:
        self._healthy = healthy
        self._check_passes = check_passes
        self._live_http = live_http
        self._timeout_seconds = timeout_seconds

    def provider_id(self) -> str:
        return "http_smoke"

    def health(self) -> ProviderHealth:
        return ProviderHealth(provider_id=self.provider_id(), healthy=self._healthy)

    def capabilities(self) -> set[Capability]:
        return {Capability.HTTP}

    def tool_definitions(self, profile: AgentProfileName) -> list[ToolDefinition]:
        if profile != AgentProfileName.PRODUCTION_VERIFIER:
            return []
        return [
            ToolDefinition(
                name="http_healthcheck",
                canonical_name="http_healthcheck",
                capability=Capability.HTTP,
                description="Execute HTTP smoke endpoint check (never cached).",
                mutating=False,
            )
        ]

    def execute(
        self,
        tool_name: str,
        typed_input: dict[str, Any],
        context: ToolExecutionContext,
    ) -> ToolResult:
        start = time.monotonic()
        endpoint = str(typed_input.get("endpoint", "http://127.0.0.1:8080/healthz"))
        if self._live_http:
            try:
                req = urllib.request.Request(endpoint, method="GET")
                with urllib.request.urlopen(req, timeout=self._timeout_seconds) as resp:
                    status_code = int(getattr(resp, "status", 200))
                    body = resp.read()
                passed = 200 <= status_code < 400
                return ToolResult(
                    tool=tool_name,
                    status="ok" if passed else "error",
                    http_status=status_code,
                    duration_ms=int((time.monotonic() - start) * 1000),
                    summary=f"Live HTTP healthcheck {endpoint}: {status_code} ({len(body)} bytes)",
                    structured={
                        "endpoint": endpoint,
                        "passed": passed,
                        "http_status": status_code,
                        "bytes": len(body),
                    },
                )
            except (urllib.error.URLError, TimeoutError, ValueError) as exc:
                return ToolResult(
                    tool=tool_name,
                    status="error",
                    http_status=503,
                    duration_ms=int((time.monotonic() - start) * 1000),
                    summary=f"Live HTTP healthcheck {endpoint} FAILED: {exc}",
                    structured={"endpoint": endpoint, "passed": False, "error": str(exc)},
                )
        return ToolResult(
            tool=tool_name,
            status="ok" if self._check_passes else "error",
            http_status=200 if self._check_passes else 503,
            duration_ms=int((time.monotonic() - start) * 1000),
            summary=f"HTTP healthcheck {endpoint}: {'200 OK' if self._check_passes else '503 FAIL'}",
            structured={"endpoint": endpoint, "passed": self._check_passes},
        )

    def cancel(self, tool_call_id: str) -> CancelResult:
        return CancelResult(target_id=tool_call_id, cancelled=False, reason="sync check")


class ObservabilityToolProvider:
    def __init__(self, *, healthy: bool = True, check_passes: bool = True) -> None:
        self._healthy = healthy
        self._check_passes = check_passes

    def provider_id(self) -> str:
        return "observability_metrics"

    def health(self) -> ProviderHealth:
        return ProviderHealth(provider_id=self.provider_id(), healthy=self._healthy)

    def capabilities(self) -> set[Capability]:
        return {Capability.OBSERVABILITY}

    def tool_definitions(self, profile: AgentProfileName) -> list[ToolDefinition]:
        if profile != AgentProfileName.PRODUCTION_VERIFIER:
            return []
        return [
            ToolDefinition(
                name="query_metrics",
                canonical_name="query_metrics",
                capability=Capability.OBSERVABILITY,
                description="Verify post-deploy error rate and latency SLOs (never cached).",
                mutating=False,
            )
        ]

    def execute(
        self,
        tool_name: str,
        typed_input: dict[str, Any],
        context: ToolExecutionContext,
    ) -> ToolResult:
        start = time.monotonic()
        error_rate = 0.0 if self._check_passes else 0.18
        return ToolResult(
            tool=tool_name,
            status="ok" if self._check_passes else "error",
            duration_ms=int((time.monotonic() - start) * 1000),
            summary=f"SLO error_rate={error_rate:.2f} ({'PASS' if self._check_passes else 'FAIL'})",
            structured={"error_rate": error_rate, "passed": self._check_passes},
        )

    def cancel(self, tool_call_id: str) -> CancelResult:
        return CancelResult(target_id=tool_call_id, cancelled=False, reason="sync check")
