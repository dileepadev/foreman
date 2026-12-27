"""How a runtime reaches its tools: in this process, or across a protocol."""

from __future__ import annotations

from typing import Protocol

from foreman.agent.tool_registry import ToolContext, ToolRegistry
from foreman.models.agent_state import ToolCall, ToolResult
from foreman.models.tenancy import Principal
from foreman.providers.base import ToolSchema

__all__ = ["LocalGateway", "ToolGateway"]


class ToolGateway(Protocol):
    async def tools(self, principal: Principal, caller: Principal) -> list[ToolSchema]:
        """What this principal can use at this moment. Asked on every step."""
        ...

    async def call(self, call: ToolCall, context: ToolContext) -> ToolResult: ...


class LocalGateway:
    def __init__(self, registry: ToolRegistry) -> None:
        self.registry = registry

    async def tools(self, principal: Principal, caller: Principal) -> list[ToolSchema]:
        return [t.as_schema() for t in self.registry.available(principal, caller)]

    async def call(self, call: ToolCall, context: ToolContext) -> ToolResult:
        return await self.registry.dispatch(call, context)
