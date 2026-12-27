"""What a request can reach: the system, who is asking, and how they asked."""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Annotated

from fastapi import Depends, Header, Request

from foreman.api.auth import ApiKeys, Authenticator, ServiceAccounts
from foreman.api.limits import DailyQuota, Refused, RequestLimiter, RunQueue
from foreman.bootstrap import Foreman
from foreman.core.config import Settings
from foreman.core.errors import PolicyViolation
from foreman.mcp_server.transport.streamable_http import StreamableHttp
from foreman.models.tenancy import Principal, Scope
from foreman.runtime.protocol import Runtime
from foreman.security.rbac import authority_of
from foreman.security.tokens import InvalidToken
from foreman.security.web import is_local_name, is_local_peer

__all__ = [
    "DEV_TENANT",
    "Caller",
    "Service",
    "ServiceDep",
    "admit_stream",
    "bearer",
    "local_caller",
    "need",
    "open_stream",
    "signed_in",
]

DEV_TENANT = "local"
MAX_FAILURES = 3

log = logging.getLogger("foreman.api")


@dataclass
class Service:
    foreman: Foreman
    runtime: Runtime
    settings: Settings
    queue: RunQueue
    quota: DailyQuota
    requests: RequestLimiter
    auth: Authenticator
    keys: ApiKeys
    accounts: ServiceAccounts
    #: Foreman's tools for other agents. Off when there is no way to know who is calling.
    mcp: StreamableHttp | None = None
    #: Streams open now, for each tenant.
    streams: dict[str, int] = field(default_factory=dict)
    #: How often each run has failed in a way nobody foresaw.
    failures: Counter[str] = field(default_factory=Counter)

    def carry_on(self, tenant_id: str, run_id: str) -> None:
        """Drive a run that is on disk, as soon as there is a place for it."""

        async def go() -> None:
            try:
                await self.runtime.recover(run_id)
            except Exception as exc:
                self.failures[run_id] += 1
                log.exception("run %s failed", run_id)
                # It is tried again, since most failures pass. One that does not would be
                # tried for ever, and nobody would be told about the order.
                if self.failures[run_id] >= MAX_FAILURES:
                    del self.failures[run_id]
                    await self.runtime.abandon(run_id, f"Failed {MAX_FAILURES} times: {_kind(exc)}")
                else:
                    await self.foreman.deps.store.touch(run_id)
            else:
                self.failures.pop(run_id, None)

        self.queue.submit(tenant_id, run_id, go)


def _kind(exc: Exception) -> str:
    return type(exc).__name__


def service(request: Request) -> Service:
    found: Service = request.app.state.service
    return found


ServiceDep = Annotated[Service, Depends(service)]


def bearer(authorization: str | None, api_key: str | None) -> str | None:
    if api_key:
        return api_key.strip()
    scheme, _, value = (authorization or "").partition(" ")
    return value.strip() if scheme.casefold() == "bearer" else None


async def signed_in(
    request: Request,
    svc: ServiceDep,
    authorization: Annotated[str | None, Header()] = None,
    x_api_key: Annotated[str | None, Header()] = None,
) -> Principal:
    """The caller. While authentication is off, that is whoever is at this machine."""
    if not svc.settings.needs_auth:
        principal = local_caller(svc.settings, request)
    else:
        principal = await svc.auth.authenticate(bearer(authorization, x_api_key))
    svc.requests.check(f"{principal.tenant_id}/{principal.principal_id}")
    return principal


def local_caller(settings: Settings, request: Request) -> Principal:
    peer = request.client.host if request.client else None
    if not (is_local_peer(peer) and is_local_name(request.headers.get("host"))):
        raise InvalidToken("authentication is off, so only this machine may call")
    return Principal(principal_id="dev", tenant_id=DEV_TENANT, role=settings.dev_role)


Caller = Annotated[Principal, Depends(signed_in)]


def need(caller: Principal, *scopes: Scope) -> None:
    """Refuse a caller without these. Being signed in is not the same as being allowed."""
    missing = [s for s in scopes if s not in authority_of(caller).scopes]
    if missing:
        raise PolicyViolation(
            f"this needs {', '.join(missing)}", rule="SCOPE_MISSING", principal=caller.principal_id
        )


@contextmanager
def open_stream(svc: Service, tenant_id: str) -> Iterator[None]:
    svc.streams[tenant_id] = svc.streams.get(tenant_id, 0) + 1
    try:
        yield
    finally:
        svc.streams[tenant_id] -= 1
        if not svc.streams[tenant_id]:
            del svc.streams[tenant_id]


def admit_stream(svc: Service, tenant_id: str, limit: int = 50) -> None:
    if svc.streams.get(tenant_id, 0) >= limit:
        raise Refused("too many open streams", status=429, retry_after=5)
