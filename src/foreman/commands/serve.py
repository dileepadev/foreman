"""The service, and the credentials for it."""

from __future__ import annotations

import asyncio
import re
from datetime import timedelta
from pathlib import Path
from typing import Annotated

import typer

from foreman.api.auth import ApiKeys, ServiceAccounts
from foreman.commands.shared import TENANT, local, operator, stop
from foreman.core.config import get_settings
from foreman.core.errors import PermanentError
from foreman.models.tenancy import Scope
from foreman.security.web import is_local_peer

keys = typer.Typer(help="API keys for machines that call the service.")
accounts = typer.Typer(help="Service accounts: callers of our own that sign for themselves.")

_BY = operator("manager").principal_id
Tenant = Annotated[str, typer.Option(help="Which tenant it is for.")]


def serve(
    host: Annotated[str, typer.Option(help="Address to listen on.")] = "127.0.0.1",
    port: Annotated[int, typer.Option(help="Port to listen on.")] = 8000,
) -> None:
    """Run the HTTP API, the event streams and the MCP endpoint."""
    try:
        import uvicorn
    except ImportError:
        raise stop("the service needs its packages: uv sync --group api") from None
    if not (get_settings().needs_auth or is_local_peer(host)):
        raise stop(
            "Authentication is off, so this only listens on 127.0.0.1.\n"
            "Set FOREMAN_AUTH_REQUIRED=true to listen elsewhere."
        )
    uvicorn.run(
        "foreman.api.main:app", host=host, port=port, log_level="info", timeout_graceful_shutdown=10
    )


def _keys() -> ApiKeys:
    app = local()
    return ApiKeys(app.database, clock=app.deps.clock, audit=app.deps.audit)


def _lifetime(text: str) -> timedelta:
    found = re.fullmatch(r"(\d+)([hd])", text)
    if not found:
        raise typer.BadParameter("write it as 12h or 90d")
    amount = int(found[1])
    return timedelta(hours=amount) if found[2] == "h" else timedelta(days=amount)


@keys.command("create")
def keys_create(
    name: Annotated[str, typer.Argument(help="What it is for.")],
    role: Annotated[str, typer.Option(help="What it may do at most.")] = "buyer",
    scope: Annotated[
        list[Scope] | None, typer.Option(help="Narrow it to these scopes. Repeat for more.")
    ] = None,
    expires: Annotated[str, typer.Option(help="12h, 90d")] = "90d",
    tenant: Tenant = TENANT,
) -> None:
    """Make a key. It is printed once and kept only as a hash."""

    async def go() -> None:
        try:
            key, record = await _keys().create(
                tenant_id=tenant,
                name=name,
                role=role,
                by=_BY,
                scopes=frozenset(scope) if scope else None,
                lifetime=_lifetime(expires),
            )
        except PermanentError as exc:
            raise stop(str(exc)) from None
        # The key alone on stdout, so it can go straight into a secret store.
        typer.echo(f"{record.key_id}, until {record.expires_at:%Y-%m-%d %H:%M} UTC.", err=True)
        typer.echo("This is the only time it is shown.", err=True)
        typer.echo(key)

    asyncio.run(go())


@keys.command("list")
def keys_list(tenant: Tenant = TENANT) -> None:
    """Every key, without the keys."""

    async def go() -> None:
        for key in await _keys().all(tenant):
            state = "revoked" if key.revoked_at else f"until {key.expires_at:%Y-%m-%d}"
            typer.echo(f"{key.key_id}  {key.shown}...  {key.role:<8} {state:<17} {key.name}")

    asyncio.run(go())


@keys.command("rotate")
def keys_rotate(
    key_id: str,
    overlap: Annotated[str, typer.Option(help="How long the old one still works.")] = "24h",
    tenant: Tenant = TENANT,
) -> None:
    """Make a replacement, and let the old key run out."""

    async def go() -> None:
        try:
            key, record = await _keys().rotate(tenant, key_id, by=_BY, overlap=_lifetime(overlap))
        except PermanentError as exc:
            raise stop(str(exc)) from None
        typer.echo(f"{record.key_id} replaces {key_id}, which ends in {overlap}.", err=True)
        typer.echo(key)

    asyncio.run(go())


@keys.command("revoke")
def keys_revoke(key_id: str, tenant: Tenant = TENANT) -> None:
    """End a key now."""

    async def go() -> None:
        try:
            await _keys().revoke(tenant, key_id, by=_BY)
        except PermanentError as exc:
            raise stop(str(exc)) from None
        typer.echo(f"{key_id} is revoked.")

    asyncio.run(go())


def _accounts() -> ServiceAccounts:
    app, settings = local(), get_settings()
    return ServiceAccounts(
        app.database,
        audience=settings.oauth_audience or "foreman",
        clock=app.deps.clock,
        audit=app.deps.audit,
    )


@accounts.command("register")
def accounts_register(
    name: str,
    public_key: Annotated[Path, typer.Option(help="A PEM file with the public key.")],
    role: Annotated[str, typer.Option(help="What it may do at most.")] = "buyer",
    tenant: Tenant = TENANT,
) -> None:
    """Accept statements signed with a key whose private half stays where it is."""

    async def go() -> None:
        try:
            await _accounts().register(
                name,
                tenant_id=tenant,
                role=role,
                public_key=public_key.read_text(encoding="utf-8"),
                by=_BY,
            )
        except (PermanentError, OSError) as exc:
            raise stop(str(exc)) from None
        typer.echo(f"service:{name} may now call as {role}.")

    asyncio.run(go())


@accounts.command("disable")
def accounts_disable(name: str) -> None:
    """Stop accepting an account."""

    async def go() -> None:
        try:
            await _accounts().disable(name, by=_BY)
        except PermanentError as exc:
            raise stop(str(exc)) from None
        typer.echo(f"service:{name} is disabled.")

    asyncio.run(go())
