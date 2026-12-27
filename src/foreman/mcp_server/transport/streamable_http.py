"""One endpoint, three verbs: POST a message, GET what the server has to say, DELETE.

A reply is plain JSON when there is nothing else to send, and a stream when progress or a
question comes first. Every event on a stream has an ID, so a dropped connection picks up
where it broke off and the work behind it never notices.

Revision 2025-11-25. See ``docs/mcp.md`` section 7.
"""

from __future__ import annotations

import asyncio
import secrets
from collections import OrderedDict, deque
from collections.abc import AsyncIterator, Awaitable, Callable, Collection
from typing import Any

from sse_starlette import EventSourceResponse
from starlette.applications import Starlette
from starlette.requests import Request as HttpRequest
from starlette.responses import JSONResponse
from starlette.responses import Response as HttpResponse
from starlette.routing import Route

from foreman.governance.audit import AuditLog
from foreman.mcp_server.auth import Challenge, ResourceServer, well_known_path
from foreman.mcp_server.protocol import (
    INVALID_REQUEST,
    PROTOCOL_VERSION,
    Request,
    RequestId,
    RpcError,
    Session,
    current_exchange,
    encode,
    parse,
)
from foreman.mcp_server.server import McpServer
from foreman.models.tenancy import Principal
from foreman.security.web import origin_allowed
from foreman.utils.clock import Clock, SystemClock

__all__ = ["SESSION_HEADER", "Authenticate", "StreamableHttp"]

SESSION_HEADER = "Mcp-Session-Id"
VERSION_HEADER = "MCP-Protocol-Version"
MAX_MESSAGE_BYTES = 4 * 1024 * 1024
HEARTBEAT_SECONDS = 15
#: Finished streams kept, so that a client can still collect an answer it missed.
KEPT_STREAMS = 20
KEPT_EVENTS = 1000

Authenticate = Callable[[HttpRequest], Awaitable[Principal]]

#: What belongs to the request being answered. Everything else is for the session.
_ABOUT_A_REQUEST = frozenset(
    {
        "notifications/progress",
        "notifications/message",
        "notifications/cancelled",
        "elicitation/create",
        "sampling/createMessage",
        "roots/list",
    }
)


class Stream:
    """Messages for one connection, numbered and kept until they cannot be missed."""

    def __init__(self, stream_id: str) -> None:
        self.stream_id = stream_id
        self.closed = False
        self.readers = 0
        self._events: deque[tuple[int, str]] = deque(maxlen=KEPT_EVENTS)
        self._last = 0
        self._changed = asyncio.Event()

    def put(self, text: str) -> None:
        self._last += 1
        self._events.append((self._last, text))
        self._wake()

    def close(self) -> None:
        self.closed = True
        self._wake()

    def _wake(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()

    def after(self, seen: int) -> list[tuple[int, str]]:
        return [(n, text) for n, text in self._events if n > seen]

    async def first(self, timeout_seconds: float) -> str | None:
        """The first message, or ``None`` when it is not here yet or never will be."""
        changed = self._changed
        if not self._events and not self.closed:
            try:
                async with asyncio.timeout(timeout_seconds):
                    await changed.wait()
            except TimeoutError:
                return None
        return self._events[0][1] if self._events else None

    async def read(self, seen: int | None) -> AsyncIterator[bytes]:
        """Server-sent events from after ``seen``, or from the start, until it closes."""
        self.readers += 1
        try:
            if seen is None:
                seen = 0
                # Gives the client an ID to come back with before there is anything to say.
                yield f"id: {self.stream_id}_0\ndata: \n\n".encode()
            while True:
                changed = self._changed
                for number, text in self.after(seen):
                    seen = number
                    yield (
                        f"id: {self.stream_id}_{number}\nevent: message\ndata: {text}\n\n".encode()
                    )
                if self.closed:
                    return
                await changed.wait()
        finally:
            self.readers -= 1


class HttpSession:
    """A session, the streams it writes to, and the one principal it belongs to."""

    def __init__(self, server: McpServer, caller: Principal, now: float) -> None:
        # Unguessable, and useless without the credentials of whoever it was given to.
        self.session_id = secrets.token_urlsafe(32)
        self.caller = caller
        self.used_at = now
        self.general = Stream("0")
        self._streams: OrderedDict[str, Stream] = OrderedDict({"0": self.general})
        self._answering: dict[RequestId, Stream] = {}
        self._made = 0
        self.session: Session = server.open(self._send, caller)

    async def _send(self, message: dict[str, Any]) -> None:
        """Choose the stream. An answer goes back the way its question came."""
        text = encode(message)
        if "method" not in message:
            stream = self._answering.get(message["id"])
            if stream:
                stream.put(text)
                self._finish(message["id"])
            return
        exchange = current_exchange.get(None)
        stream = None
        if message["method"] in _ABOUT_A_REQUEST and exchange and exchange.request_id is not None:
            stream = self._answering.get(exchange.request_id)
        (stream or self.general).put(text)

    def _finish(self, request_id: RequestId) -> None:
        if stream := self._answering.pop(request_id, None):
            stream.close()

    async def ask(self, request: Request) -> Stream:
        """Start answering a request, on a stream of its own."""
        if request.id in self._answering:
            raise RpcError(INVALID_REQUEST, "this id is already in use")
        self._made += 1
        stream = Stream(str(self._made))
        self._streams[stream.stream_id] = stream
        for old in [k for k, s in self._streams.items() if s.closed][:-KEPT_STREAMS]:
            del self._streams[old]
        self._answering[request.id] = stream
        work = await self.session.accept(request)
        if work:
            # A cancelled request is never answered, so its stream has to end some other way.
            work.add_done_callback(lambda _: self._finish(request.id))
        return stream

    def find(self, event_id: str) -> tuple[Stream, int] | None:
        """The stream and position a ``Last-Event-ID`` names."""
        stream_id, _, number = event_id.partition("_")
        stream = self._streams.get(stream_id)
        if stream is None or not (number.isascii() and number.isdigit()):
            return None
        return stream, int(number)

    @property
    def busy(self) -> bool:
        return bool(self._answering) or any(s.readers for s in self._streams.values())

    async def close(self) -> None:
        await self.session.close()
        for stream in self._streams.values():
            stream.close()


class StreamableHttp:
    def __init__(
        self,
        server: McpServer,
        *,
        authenticate: Authenticate,
        allowed_origins: Collection[str],
        resource: ResourceServer | None = None,
        audit: AuditLog | None = None,
        clock: Clock | None = None,
        idle_seconds: float = 1800.0,
        max_sessions_per_caller: int = 20,
        json_within_seconds: float = 0.5,
    ) -> None:
        self._server = server
        self._authenticate = authenticate
        self._origins = frozenset(allowed_origins)
        self._resource = resource
        self._audit = audit if audit is not None else AuditLog()
        self._clock = clock or SystemClock()
        self._idle = idle_seconds
        self._max_sessions = max_sessions_per_caller
        self._json_within = json_within_seconds
        self._sessions: dict[str, HttpSession] = {}

    # --- The endpoint ------------------------------------------------------------------

    async def handle(self, request: HttpRequest) -> HttpResponse:
        """Every check that does not depend on the message, and then the verb."""
        if not origin_allowed(request.headers.get("origin"), self._origins):
            return _refuse(403, "this origin may not call the server")
        try:
            caller = await self._authenticate(request)
            await self._drop_idle()
            match request.method:
                case "POST":
                    return await self._post(request, caller)
                case "GET":
                    return await self._get(request, caller)
                case "DELETE":
                    found = await self._session(request, caller)
                    del self._sessions[found.session_id]
                    await found.close()
                    return HttpResponse(status_code=204)
            return _refuse(405, "use POST, GET or DELETE", {"Allow": "POST, GET, DELETE"})
        except Challenge as exc:
            return _refuse(exc.status, str(exc), {"WWW-Authenticate": exc.header})
        except _Refusal as exc:
            return _refuse(exc.status, str(exc))

    async def metadata(self, request: HttpRequest) -> HttpResponse:
        if self._resource is None:
            return _refuse(404, "no authorization server is configured")
        return JSONResponse(self._resource.metadata, headers={"Cache-Control": "max-age=3600"})

    def app(self, path: str = "/mcp") -> Starlette:
        """The endpoint on its own, for a server that offers nothing else."""
        return Starlette(
            routes=[
                Route(path, self.handle, methods=["GET", "POST", "DELETE"]),
                Route(well_known_path("/"), self.metadata),
                Route(well_known_path(path), self.metadata),
            ]
        )

    async def close(self) -> None:
        for session in list(self._sessions.values()):
            await session.close()
        self._sessions.clear()

    # --- Verbs -------------------------------------------------------------------------

    async def _post(self, request: HttpRequest, caller: Principal) -> HttpResponse:
        accept = request.headers.get("accept", "")
        if not ("application/json" in accept and "text/event-stream" in accept):
            raise _Refusal(406, "accept both application/json and text/event-stream")
        if request.headers.get("content-type", "").partition(";")[0] != "application/json":
            raise _Refusal(415, "send application/json")
        try:
            message = parse(await _body(request))
        except RpcError as exc:
            error = {"jsonrpc": "2.0", "id": None, "error": exc.body()}
            return JSONResponse(error, status_code=400)
        headers = {}
        if isinstance(message, Request) and message.method == "initialize":
            session = await self._open(request, caller)
            headers[SESSION_HEADER] = session.session_id
        else:
            session = await self._session(request, caller)
        if not isinstance(message, Request):
            await session.session.accept(message)
            return HttpResponse(status_code=202)
        if self._resource:
            needed = self._server.required_scope(message.method, message.params)
            await self._resource.check_scope(caller, needed)
        try:
            stream = await session.ask(message)
        except RpcError as exc:
            reply = {"jsonrpc": "2.0", "id": message.id, "error": exc.body()}
            return JSONResponse(reply, status_code=400)
        first = await stream.first(self._json_within)
        if stream.closed and len(stream.after(0)) <= 1:
            if first is None:  # Cancelled before it said anything.
                return HttpResponse(status_code=202, headers=headers)
            return HttpResponse(first, media_type="application/json", headers=headers)
        return _events(stream, None, headers)

    async def _get(self, request: HttpRequest, caller: Principal) -> HttpResponse:
        if "text/event-stream" not in request.headers.get("accept", ""):
            raise _Refusal(406, "accept text/event-stream")
        session = await self._session(request, caller)
        if last := request.headers.get("last-event-id"):
            found = session.find(last)
            if found is None:
                raise _Refusal(404, "that stream is not kept any more")
            return _events(*found, {})
        if session.general.readers:
            raise _Refusal(409, "this session is already listening")
        return _events(session.general, None, {})

    # --- Sessions ----------------------------------------------------------------------

    async def _open(self, request: HttpRequest, caller: Principal) -> HttpSession:
        if SESSION_HEADER in request.headers:
            raise _Refusal(400, "initialize starts a session, so it cannot name one")
        mine = [s for s in self._sessions.values() if s.caller == caller]
        if len(mine) >= self._max_sessions:
            raise _Refusal(429, "too many sessions")
        session = HttpSession(self._server, caller, self._clock.monotonic())
        self._sessions[session.session_id] = session
        await self._audit.arecord(
            tenant_id=caller.tenant_id,
            principal=caller.principal_id,
            action="mcp:session",
            decision="opened",
            reason="tools run as the agent, on the agent's own credentials, for this caller",
        )
        return session

    async def _session(self, request: HttpRequest, caller: Principal) -> HttpSession:
        version = request.headers.get(VERSION_HEADER)
        if version is not None and version != PROTOCOL_VERSION:
            raise _Refusal(400, f"this server speaks {PROTOCOL_VERSION}")
        session_id = request.headers.get(SESSION_HEADER)
        if session_id is None:
            raise _Refusal(400, f"{SESSION_HEADER} is missing")
        session = self._sessions.get(session_id)
        if session is None:
            raise _Refusal(404, "no such session")
        if session.caller != caller:
            # A stolen ID, or a token with other rights than it was opened with. The answer
            # is the same as for an ID that never existed.
            await self._audit.arecord(
                tenant_id=caller.tenant_id,
                principal=caller.principal_id,
                action="mcp:session",
                decision="denied",
                reason="the session belongs to another principal",
            )
            raise _Refusal(404, "no such session")
        session.used_at = self._clock.monotonic()
        return session

    async def _drop_idle(self) -> None:
        now = self._clock.monotonic()
        for session in list(self._sessions.values()):
            if now - session.used_at > self._idle and not session.busy:
                del self._sessions[session.session_id]
                await session.close()


class _Refusal(Exception):  # noqa: N818
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _refuse(status: int, message: str, headers: dict[str, str] | None = None) -> JSONResponse:
    body = {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": INVALID_REQUEST, "message": message},
    }
    return JSONResponse(body, status_code=status, headers=headers)


async def _body(request: HttpRequest) -> bytes:
    taken = bytearray()
    async for chunk in request.stream():
        taken += chunk
        if len(taken) > MAX_MESSAGE_BYTES:
            raise _Refusal(413, "the message is too large")
    return bytes(taken)


def _events(stream: Stream, seen: int | None, headers: dict[str, str]) -> EventSourceResponse:
    # It also ends the stream when the server is stopping. A stream left open would hold
    # the whole process up.
    return EventSourceResponse(
        stream.read(seen),
        ping=HEARTBEAT_SECONDS,
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no", **headers},
    )
