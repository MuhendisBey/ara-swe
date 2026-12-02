"""MessageBus port and V1 InProcessMessageBus (D07, ADR-009)."""

from __future__ import annotations

from typing import Protocol

from control_plane.domain.messages import AgentMessage


class MessageBus(Protocol):
    def publish(self, message: AgentMessage) -> None: ...

    def history(self, task_id: str | None = None) -> list[AgentMessage]: ...


class InProcessMessageBus:
    """Typed in-process AgentMessage dispatch bus keeping full causal audit history."""

    def __init__(self) -> None:
        self._messages: list[AgentMessage] = []

    def publish(self, message: AgentMessage) -> None:
        self._messages.append(message)

    def history(self, task_id: str | None = None) -> list[AgentMessage]:
        if task_id is None:
            return list(self._messages)
        return [m for m in self._messages if m.task_id == task_id]
