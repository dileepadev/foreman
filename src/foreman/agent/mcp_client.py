"""Uses tools that live on an MCP server, with the official SDK.

Remote tools are put in an ordinary :class:`ToolRegistry`, so a call is checked,
limited, audited and deduplicated here before it is sent. The server checks again
on its side. Neither trusts the other to have done it.

Needs the ``mcp`` dependency group. See ``docs/mcp.md`` section 11.
"""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import mcp_types
from mcp import ClientSession, StdioServerParameters, stdio_client
from mcp.shared.exceptions import MCPError
from pydantic import BaseModel, ConfigDict, create_model

from foreman.agent.tool_registry import ToolContext, ToolRegistry, ToolSpec
from foreman.agent.toolset import terms_of
from foreman.core.errors import (
    ConflictError,
    ForemanError,
    HumanRequired,
    PermanentError,
    PolicyViolation,
    ToolError,
    TransientError,
)
from foreman.core.jsonsafe import dumps, loads
from foreman.models.tenancy import Scope
from foreman.security.guardrails.base import LineTerms
from foreman.security.injection import delimit
from foreman.security.mcp_threats import (
    PinStatus,
    ToolPins,
    inspect_description,
    quoted_description,
)
from foreman.utils.retry import CircuitBreaker

__all__ = ["FOREMAN", "FOREMAN_TOOLS", "RemoteServer", "ToolGrant", "attach", "stdio_session"]

ERROR_META = "foreman/error"


@dataclass(frozen=True)
class ToolGrant:
    """What we allow a remote tool to be. Its own claims about itself do not count.

    A server's ``readOnlyHint`` is a hint from the party being checked. A tool with
    no grant is not registered at all.
    """

    scope: Scope
    mutates: bool = False
    max_value: Decimal | None = None
    terms: Callable[[Mapping[str, Any]], LineTerms] | None = None
    injected: frozenset[str] = frozenset()


#: Foreman's own server, seen from outside.
FOREMAN_TOOLS: dict[str, ToolGrant] = {
    "get_purchase_order": ToolGrant(Scope.READ_ORDERS),
    "get_supplier": ToolGrant(Scope.READ_SUPPLIERS),
    "get_shipment": ToolGrant(Scope.READ_LOGISTICS),
    "search_contracts": ToolGrant(Scope.READ_CONTRACTS),
    "assess_impact": ToolGrant(Scope.READ_LOGISTICS),
    "confirm_order_line": ToolGrant(
        Scope.WRITE_ORDERS,
        mutates=True,
        max_value=Decimal(25_000),
        terms=terms_of,
        injected=frozenset({"idempotency_key"}),
    ),
    "escalate_to_buyer": ToolGrant(
        Scope.WRITE_ESCALATIONS, mutates=True, injected=frozenset({"idempotency_key", "diff"})
    ),
}


@dataclass(frozen=True)
class RemoteServer:
    name: str
    grants: Mapping[str, ToolGrant]
    #: Ours. Its descriptions are used as written and its tools keep their short names.
    trusted: bool = False
    timeout_seconds: float = 30.0


#: Foreman's own server, run by us.
FOREMAN = RemoteServer("foreman", FOREMAN_TOOLS, trusted=True)


@dataclass
class Attached:
    """What came of connecting: what is usable, and what was left out and why."""

    tools: list[str] = field(default_factory=list)
    refused: dict[str, str] = field(default_factory=dict)


@asynccontextmanager
async def stdio_session(
    *arguments: str,
    command: Sequence[str] = (sys.executable, "-m", "foreman.mcp_server"),
    environment: Mapping[str, str] | None = None,
    **callbacks: Any,
) -> AsyncIterator[ClientSession]:
    """Start a server as a subprocess, Foreman's own unless told otherwise.

    The subprocess gets a minimal environment and whatever is named here. It does not
    inherit this process's keys.
    """
    parameters = StdioServerParameters(
        command=command[0], args=[*command[1:], *arguments], env=dict(environment or {})
    )
    async with (
        stdio_client(parameters) as (read, write),
        ClientSession(read, write, **callbacks) as session,
    ):
        await session.initialize()
        yield session


async def _discover(session: ClientSession) -> list[mcp_types.Tool]:
    """Every tool, across every page. The cursor is passed back untouched."""
    found: list[mcp_types.Tool] = []
    cursor: str | None = None
    for _ in range(50):
        shown = await session.list_tools(params=mcp_types.PaginatedRequestParams(cursor=cursor))
        found += shown.tools
        cursor = shown.next_cursor
        if cursor is None:
            break
    return found


async def attach(
    registry: ToolRegistry, session: ClientSession, server: RemoteServer, pins: ToolPins
) -> Attached:
    """Register a server's tools, or register them again after ``list_changed``."""
    outcome = Attached()
    breaker = CircuitBreaker(server.name)
    offered = {tool.name: tool for tool in await _discover(session)}
    for name, tool in offered.items():
        grant = server.grants.get(name)
        definition = tool.model_dump(by_alias=True, mode="json", exclude_none=True)
        if grant is None:
            outcome.refused[name] = "no scope has been granted to it"
        elif await pins.check(server.name, definition) is PinStatus.CHANGED:
            outcome.refused[name] = "its definition changed since it was accepted"
        elif not server.trusted and inspect_description(definition):
            outcome.refused[name] = "its description reads like an attack"
        else:
            local = _local_name(server, name)
            registry.install(_spec(server, definition, grant, session, breaker, local))
            registry.restore(local)
            outcome.tools.append(local)
    # Gone, or no longer acceptable. Either way nothing may choose it.
    for name in server.grants:
        local = _local_name(server, name)
        if local not in outcome.tools and registry.get(local):
            registry.withdraw(local)
    return outcome


def _local_name(server: RemoteServer, tool: str) -> str:
    return tool if server.trusted else f"{server.name}.{tool}"


def _spec(
    server: RemoteServer,
    definition: dict[str, Any],
    grant: ToolGrant,
    session: ClientSession,
    breaker: CircuitBreaker,
    local: str,
) -> ToolSpec:
    remote = str(definition["name"])

    async def forward(context: ToolContext, **arguments: Any) -> dict[str, Any]:
        async def send() -> mcp_types.CallToolResult:
            try:
                return await session.call_tool(
                    remote,
                    _plain(arguments),
                    read_timeout_seconds=server.timeout_seconds,
                    meta=_meta(context) if server.trusted else None,
                )
            except MCPError as exc:
                raise TransientError(f"{server.name}: {exc}") from exc

        return _content(server, remote, await breaker.call(send))

    full = dict(definition["inputSchema"])
    shown = {
        **full,
        "properties": {
            k: v for k, v in full.get("properties", {}).items() if k not in grant.injected
        },
        "required": [r for r in full.get("required", []) if r not in grant.injected],
    }
    return ToolSpec(
        name=local,
        description=(
            str(definition.get("description", ""))
            if server.trusted
            else quoted_description(server.name, definition)
        ),
        mutates=grant.mutates,
        required_scope=grant.scope,
        handler=forward,
        arguments=_arguments(local, shown),
        injected=grant.injected,
        max_value=grant.max_value,
        terms=grant.terms,
        connector=local,
        timeout_seconds=server.timeout_seconds + 5,
        wants_context="context",
        _schemas={True: shown, False: full},
    )


def _arguments(name: str, schema: Mapping[str, Any]) -> type[BaseModel]:
    """Only presence is checked here. The server holds the schema, so it validates."""
    fields: dict[str, Any] = dict.fromkeys(schema.get("required", []), (Any, ...))
    return create_model(f"{name}_arguments", __config__=ConfigDict(extra="allow"), **fields)


def _plain(arguments: Mapping[str, Any]) -> dict[str, Any]:
    plain: dict[str, Any] = loads(dumps(arguments))
    return plain


def _meta(context: ToolContext) -> Any:
    """Correlation only. The server decides who is acting from its own session."""
    return {"foreman/run": context.run_id, "foreman/earlierKeys": list(context.earlier_keys)}


def _content(server: RemoteServer, tool: str, result: mcp_types.CallToolResult) -> dict[str, Any]:
    text = "\n".join(c.text for c in result.content if isinstance(c, mcp_types.TextContent))
    if result.is_error:
        error = (result.meta or {}).get(ERROR_META) if server.trusted else None
        if not isinstance(error, dict):
            quoted = delimit(text[:500], f"mcp://{server.name}/{tool}")
            raise ToolError(
                f"{server.name} reported a failure. {quoted}",
                error_type="precondition",
                suggestion="Send this line to a person instead.",
            )
        raise _as_raised(server, error)
    if server.trusted:
        return dict(result.structured_content or {})
    # Someone else's words. They reach the model as a quotation and nothing more.
    return {"text": delimit(text[:8000], f"mcp://{server.name}/{tool}")}


def _as_raised(server: RemoteServer, error: Mapping[str, Any]) -> ForemanError:
    """The failure as it would have been raised here, so a runtime cannot tell the difference."""
    message, rule = str(error.get("message", "")), str(error.get("rule", ""))
    match error.get("kind"):
        case "policy":
            return PolicyViolation(message, rule=rule, principal=server.name)
        case "human_required":
            return HumanRequired(message, rule=rule)
        case "conflict":
            return ConflictError(message)
        case "unavailable":
            return TransientError(message)
        case "validation" | "precondition" | "not_found" as kind:
            return ToolError(message, error_type=kind, suggestion=str(error.get("suggestion", "")))
        case _:
            return PermanentError(message)
