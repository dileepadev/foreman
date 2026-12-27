"""The service: ``uvicorn foreman.api.main:app``.

Building the system happens when the service starts and not when this is imported, so
importing it reads no settings and touches no file.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from foreman import __version__
from foreman.api import history, review, runs
from foreman.api.auth import ApiKeys, Authenticator, ServiceAccounts
from foreman.api.context import Service, ServiceDep, local_caller
from foreman.api.limits import DailyQuota, Refused, RequestLimiter, RunQueue
from foreman.bootstrap import Foreman, from_settings
from foreman.core.config import Settings, get_settings
from foreman.core.errors import (
    BudgetExceeded,
    ConflictError,
    ForemanError,
    NotFound,
    Paused,
    PermanentError,
    PolicyViolation,
    TransientError,
)
from foreman.mcp_server.auth import WELL_KNOWN, Challenge, ResourceServer
from foreman.mcp_server.transport.streamable_http import StreamableHttp
from foreman.models.tenancy import Principal
from foreman.runtime.protocol import Runtime
from foreman.security.masking import mask_secrets
from foreman.security.tokens import InvalidToken, Jwks, TokenValidator
from foreman.security.web import origin_allowed

__all__ = ["app", "create_app", "make_service"]

log = logging.getLogger("foreman.api")

MAX_BODY_BYTES = 1024 * 1024
#: How often to age reviews, send notices and pick up runs nobody is driving.
UPKEEP_SECONDS = 10.0
AUDIENCE = "foreman"


def make_service(foreman: Foreman, settings: Settings, runtime: Runtime | None = None) -> Service:
    clock, audit, db = foreman.deps.clock, foreman.deps.audit, foreman.database
    keys = ApiKeys(db, clock=clock, audit=audit)
    accounts = ServiceAccounts(
        db, audience=settings.oauth_audience or AUDIENCE, clock=clock, audit=audit
    )
    tokens = None
    if settings.oauth_issuer and settings.oauth_audience and settings.oauth_jwks_url:
        tokens = TokenValidator(
            issuer=settings.oauth_issuer,
            audience=settings.oauth_audience,
            keys=Jwks(settings.oauth_jwks_url, clock=clock),
        )
    mcp = _mcp(foreman, settings)
    return Service(
        foreman=foreman,
        runtime=runtime or foreman.runtime,
        settings=settings,
        queue=RunQueue(
            max_running=settings.max_concurrent_runs,
            max_per_tenant=settings.max_runs_per_tenant,
            max_queued=settings.max_queued_runs,
            clock=clock,
        ),
        quota=DailyQuota(
            foreman.deps.store,
            max_tokens=settings.max_tokens_per_day,
            max_cost_cents=settings.max_cost_per_day_cents,
            clock=clock,
        ),
        requests=RequestLimiter(settings.requests_per_minute, clock),
        auth=Authenticator(keys=keys, accounts=accounts, tokens=tokens, audit=audit, clock=clock),
        keys=keys,
        accounts=accounts,
        mcp=mcp,
    )


def _mcp(foreman: Foreman, settings: Settings) -> StreamableHttp | None:
    """The MCP endpoint. It takes only tokens issued for it, or nobody but this machine."""
    clock, audit = foreman.deps.clock, foreman.deps.audit
    resource = None
    if settings.oauth_issuer and settings.oauth_jwks_url:
        resource = ResourceServer(
            resource_url=settings.mcp_resource_url,
            validator=TokenValidator(
                issuer=settings.oauth_issuer,
                audience=settings.mcp_resource_url,
                keys=Jwks(settings.oauth_jwks_url, clock=clock),
            ),
            audit=audit,
        )
    if settings.needs_auth and resource is None:
        log.warning("the MCP endpoint is off: it needs the oauth settings")
        return None

    async def authenticate(request: Request) -> Principal:
        if settings.needs_auth and resource:
            return await resource.authenticate(request.headers.get("authorization"))
        try:
            return local_caller(settings, request)
        except InvalidToken as exc:
            raise Challenge(401, exc.reason, "Bearer") from exc

    return StreamableHttp(
        foreman.mcp_server(),
        authenticate=authenticate,
        allowed_origins=settings.allowed_origins,
        resource=resource if settings.needs_auth else None,
        audit=audit,
        clock=clock,
    )


# --- Upkeep ---------------------------------------------------------------------------


async def upkeep(svc: Service) -> None:
    """One round of what must happen whether or not anybody calls."""
    deps = svc.foreman.deps
    for item in await deps.reviews.age():
        await deps.audit.arecord(
            tenant_id=item.tenant_id,
            principal="policy:review-ageing",
            action=f"review:{item.line_id}",
            decision=item.status if item.status != "open" else "sent_to_manager",
            run_id=item.run_id,
        )
    for run in await deps.store.runs(interrupted=True):
        if run.run_id not in svc.queue:
            svc.carry_on(run.tenant_id, run.run_id)
    if svc.foreman.notifier:
        await svc.foreman.notifier.deliver_due()


async def _keep_up(svc: Service, every: float) -> None:
    while True:
        try:
            await upkeep(svc)
        except Exception:
            # Tried again in a moment. A failure here must not end the loop for good.
            log.exception("upkeep failed")
        await asyncio.sleep(every)


# --- The edge ---------------------------------------------------------------------------


class Edge:
    """Refuses what should not reach a handler: a strange page, or a body too large to hold."""

    def __init__(self, app: ASGIApp, *, max_body: int = MAX_BODY_BYTES) -> None:
        self._app = app
        self._max_body = max_body

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        request = Request(scope)
        svc: Service | None = getattr(scope["app"].state, "service", None)
        allowed = svc.settings.allowed_origins if svc else []
        if not origin_allowed(request.headers.get("origin"), allowed):
            await _problem(403, "origin", "this origin may not call the service")(
                scope, receive, send
            )
            return
        declared = request.headers.get("content-length", "0")
        if not declared.isdigit() or int(declared) > self._max_body:
            await _problem(413, "too_large", f"over {self._max_body} bytes")(scope, receive, send)
            return
        taken = 0

        async def measured() -> Message:
            nonlocal taken
            message = await receive()
            taken += len(message.get("body", b""))
            if taken > self._max_body:
                raise HTTPException(413, f"over {self._max_body} bytes")
            return message

        async def guarded(message: Message) -> None:
            if message["type"] == "http.response.start":
                message.setdefault("headers", []).extend(_SAFE_HEADERS)
            await send(message)

        await self._app(scope, measured, guarded)


_SAFE_HEADERS = [
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
]


# --- Errors -----------------------------------------------------------------------------


def _problem(
    status: int,
    kind: str,
    message: str,
    headers: dict[str, str] | None = None,
    **more: Any,
) -> JSONResponse:
    body = {"error": {"type": kind, "message": mask_secrets(message), **more}}
    return JSONResponse(body, status_code=status, headers=headers)


def _answer(exc: Exception) -> JSONResponse:
    """The status that tells a caller what to do next, and none of what went on inside."""
    match exc:
        case InvalidToken():
            log.info("refused a caller: %s", exc.reason)
            return _problem(401, "unauthenticated", str(exc), {"WWW-Authenticate": "Bearer"})
        case Refused():
            after = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
            return _problem(exc.status, "refused", str(exc), after)
        case PolicyViolation():
            return _problem(403, "policy", str(exc), rule=exc.rule)
        case BudgetExceeded():
            return _problem(402, "budget", str(exc), scope=exc.scope)
        case NotFound():
            return _problem(404, "not_found", str(exc))
        case Paused():
            return _problem(503, "paused", str(exc))
        case ConflictError() | PermanentError():
            return _problem(409, "conflict", str(exc))
        case TransientError():
            wait = str(int(exc.retry_after_seconds or 5))
            return _problem(503, "unavailable", "try again shortly", {"Retry-After": wait})
        case _:
            log.error("request failed: %s", mask_secrets(f"{type(exc).__name__}: {exc}"))
            return _problem(500, "internal", "something went wrong here")


# --- Assembly ---------------------------------------------------------------------------


def create_app(
    foreman: Foreman | None = None,
    settings: Settings | None = None,
    *,
    runtime: Runtime | None = None,
    upkeep_seconds: float = UPKEEP_SECONDS,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        chosen = settings or get_settings()
        system = foreman if foreman is not None else await asyncio.to_thread(from_settings, chosen)
        svc = app.state.service = make_service(system, chosen, runtime)
        loop = asyncio.create_task(_keep_up(svc, upkeep_seconds))
        try:
            yield
        finally:
            loop.cancel()
            # From here a dropped run is unfinished, not cancelled. It is on disk, and the
            # next process to start will find it.
            system.deps.leaving.set()
            left = await svc.queue.drain()
            if svc.mcp:
                await svc.mcp.close()
            if left:
                log.warning("%d runs were left to be carried on later", len(left))

    app = FastAPI(
        title="Foreman",
        version=__version__,
        summary="An enterprise agent platform that shows its work.",
        lifespan=lifespan,
    )
    app.add_middleware(Edge)
    # Order matters: /runs/{run_id} must not swallow a route declared later.
    for part in (runs, history, review):
        app.include_router(part.router)

    async def mcp(request: Request) -> Response:
        svc: Service = request.app.state.service
        if svc.mcp is None:
            return _problem(404, "not_found", "the MCP endpoint is not configured")
        if request.url.path.startswith(WELL_KNOWN):
            return await svc.mcp.metadata(request)
        return await svc.mcp.handle(request)

    app.add_route("/mcp", mcp, methods=["GET", "POST", "DELETE"], include_in_schema=False)
    for path in (WELL_KNOWN, f"{WELL_KNOWN}/mcp"):
        app.add_route(path, mcp, methods=["GET"], include_in_schema=False)

    @app.get("/health", tags=["health"])
    async def health() -> dict[str, str]:
        """Whether this process answers. Says nothing about what it depends on."""
        return {"status": "ok", "version": __version__}

    @app.get("/health/ready", tags=["health"])
    async def ready(svc: ServiceDep) -> JSONResponse:
        """Whether it can do its work now: the systems it needs, and its own store."""
        states = await asyncio.gather(*(c.health() for c in svc.foreman.systems.all()))
        up = {s.connector: s.healthy for s in states}
        return JSONResponse(
            {
                "status": "ok" if all(up.values()) else "degraded",
                "systems": up,
                "runs": {"running": svc.queue.running, "queued": svc.queue.queued},
            },
            status_code=200 if up.get("erp") else 503,
        )

    @app.exception_handler(RequestValidationError)
    async def invalid(_: Request, exc: RequestValidationError) -> JSONResponse:
        # Where and why, and never the value. It may be the very thing that is wrong with it.
        problems = [{"at": ".".join(map(str, e["loc"])), "why": e["msg"]} for e in exc.errors()]
        return _problem(422, "invalid", "the request is not valid", problems=problems)

    @app.exception_handler(HTTPException)
    async def refused(_: Request, exc: HTTPException) -> JSONResponse:
        return _problem(exc.status_code, "http", str(exc.detail), dict(exc.headers or {}))

    async def failed(_: Request, exc: Exception) -> JSONResponse:
        return _answer(exc)

    app.add_exception_handler(ForemanError, failed)
    app.add_exception_handler(Exception, failed)
    return app


app = create_app()
