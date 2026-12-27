"""``python -m foreman.mcp_server``: the server over stdio.

Over HTTP it is part of the service: ``foreman serve`` puts it at ``/mcp``.

The process is the trust boundary, so whoever starts it says who it acts for.
"""

from __future__ import annotations

import asyncio
from typing import Annotated

import typer

from foreman.bootstrap import Paths, build
from foreman.core.config import get_settings
from foreman.mcp_server.transport.stdio import serve_stdio
from foreman.models.tenancy import Principal
from foreman.scenarios import SCENARIOS
from foreman.security.rbac import ROLES


def main(
    tenant: Annotated[str, typer.Option(help="Tenant to act in.")] = "local",
    role: Annotated[str, typer.Option(help="Role of the person this acts for.")] = "buyer",
    scenario: Annotated[
        str | None, typer.Option(help="Serve one scenario's systems, with its faults.")
    ] = None,
    durable: Annotated[
        bool, typer.Option(help="Use the configured run store and audit log, not memory.")
    ] = False,
) -> None:
    """Serve Foreman's tools, resources and prompts over stdio."""
    if role not in ROLES:
        raise typer.BadParameter(f"role must be one of {', '.join(sorted(ROLES))}")
    chosen = SCENARIOS[scenario] if scenario else None
    foreman = build(
        world=chosen.world() if chosen else None,
        paths=Paths.from_settings(get_settings()) if durable else None,
    )
    if chosen and chosen.faults:
        chosen.faults(foreman.mocks)
    caller = Principal(principal_id=f"stdio:{role}", tenant_id=tenant, role=role)
    asyncio.run(serve_stdio(foreman.mcp_server(), caller))


if __name__ == "__main__":
    typer.run(main)
