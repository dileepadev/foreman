"""JSON-RPC 2.0 framing, the lifecycle and capability negotiation, by hand.

Three message shapes, and the difference between them is structural here. A
notification handler returns ``None`` and never sees an ID, so there is nothing to
reply with even by mistake.

Revision 2025-11-25. See ``docs/mcp.md`` sections 2 and 3.
"""

from __future__ import annotations

import asyncio
import itertools
from collections.abc import Awaitable, Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final, Protocol

from foreman.core.errors import ForemanError
from foreman.core.jsonsafe import dumps, loads
from foreman.models.tenancy import Principal
from foreman.security.masking import mask_secrets

__all__ = [
    "INTERNAL_ERROR",
    "INVALID_PARAMS",
    "INVALID_REQUEST",
    "METHOD_NOT_FOUND",
    "PARSE_ERROR",
    "PROTOCOL_VERSION",
    "RESOURCE_NOT_FOUND",
    "Exchange",
    "Features",
    "Notification",
    "Phase",
    "Request",
    "RequestId",
    "Response",
    "RpcError",
    "Session",
    "current_exchange",
    "encode",
    "parse",
]

PROTOCOL_VERSION: Final = "2025-11-25"

PARSE_ERROR: Final = -32700
INVALID_REQUEST: Final = -32600
METHOD_NOT_FOUND: Final = -32601
INVALID_PARAMS: Final = -32602
INTERNAL_ERROR: Final = -32603
RESOURCE_NOT_FOUND: Final = -32002

RequestId = str | int
Send = Callable[[dict[str, Any]], Awaitable[None]]

#: Requests one session may have in progress. More than this is refused, not queued.
MAX_IN_FLIGHT: Final = 64


class RpcError(ForemanError):
    """A protocol fault. For the client's developer, never for the model."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.data = data

    def body(self) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code, "message": str(self)}
        return error if self.data is None else error | {"data": self.data}


# --- Messages ------------------------------------------------------------------


@dataclass(frozen=True)
class Request:
    id: RequestId
    method: str
    params: dict[str, Any]


@dataclass(frozen=True)
class Notification:
    method: str
    params: dict[str, Any]


@dataclass(frozen=True)
class Response:
    id: RequestId
    result: dict[str, Any] | None
    error: dict[str, Any] | None


def encode(message: Mapping[str, Any]) -> str:
    """One line. A newline inside a message would split it in two for the reader."""
    text = dumps(message)
    assert "\n" not in text
    return text


def _is_id(value: Any) -> bool:
    # A bool is an int in Python and is not an ID in JSON-RPC.
    return isinstance(value, str | int) and not isinstance(value, bool)


def parse(raw: str | bytes) -> Request | Notification | Response:
    """Read one message. Raises :class:`RpcError` carrying the ID when there is one."""
    try:
        body = loads(raw)
    except (ValueError, RecursionError):
        raise RpcError(PARSE_ERROR, "not valid JSON") from None
    if isinstance(body, list):
        raise RpcError(INVALID_REQUEST, "batches are not part of this protocol revision")
    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0":
        raise RpcError(INVALID_REQUEST, 'expected an object with "jsonrpc": "2.0"')
    if "method" not in body:
        if _is_id(body.get("id")) and ("result" in body) != ("error" in body):
            result, error = body.get("result"), body.get("error")
            if isinstance(result if error is None else error, dict):
                return Response(body["id"], result, error)
        raise RpcError(INVALID_REQUEST, "neither a request nor a response")
    method, params = body["method"], body.get("params", {})
    if not isinstance(method, str):
        raise RpcError(INVALID_REQUEST, "method must be a string")
    if "id" not in body:
        return Notification(method, params if isinstance(params, dict) else {})
    if not _is_id(body["id"]):
        raise RpcError(INVALID_REQUEST, "id must be a string or an integer")
    if not isinstance(params, dict):
        raise InvalidParamsError(body["id"], "params must be an object")
    return Request(body["id"], method, params)


class InvalidParamsError(RpcError):
    """Bad parameters on a request whose ID is known, so the reply can carry it."""

    def __init__(self, request_id: RequestId, message: str) -> None:
        super().__init__(INVALID_PARAMS, message)
        self.request_id = request_id


# --- What a server offers --------------------------------------------------------


@dataclass
class Exchange:
    """One request being answered: who asked, and the ways back to them."""

    session: Session
    request_id: RequestId | None = None
    progress_token: str | int | None = None
    _last: int = -1

    async def progress(self, done: int, total: int | None = None, message: str = "") -> None:
        """Report progress, only when it was asked for and only when it moved."""
        if self.progress_token is None or done <= self._last:
            return
        self._last = done
        params: dict[str, Any] = {"progressToken": self.progress_token, "progress": done}
        if total is not None:
            params["total"] = total
        if message:
            params["message"] = message
        await self.session.notify("notifications/progress", params)


#: The request being answered by the current task, for handlers that need the session.
current_exchange: ContextVar[Exchange] = ContextVar("current_exchange")


class Features(Protocol):
    """What :class:`Session` needs from a server. The features live there, not here."""

    @property
    def info(self) -> dict[str, Any]: ...
    @property
    def capabilities(self) -> dict[str, Any]: ...
    @property
    def instructions(self) -> str: ...

    async def handle(self, method: str, params: dict[str, Any], exchange: Exchange) -> Any: ...


class Phase(StrEnum):
    NEW = "new"
    INITIALIZING = "initializing"
    READY = "ready"
    CLOSED = "closed"


@dataclass(eq=False)
class Session:
    """One conversation. Knows the rules of the protocol and nothing about orders."""

    server: Features
    send: Send
    caller: Principal
    phase: Phase = Phase.NEW
    client_capabilities: dict[str, Any] = field(default_factory=dict)
    client_info: dict[str, Any] = field(default_factory=dict)
    log_level: str = "warning"
    subscriptions: set[str] = field(default_factory=set)
    #: What this session's client answered to earlier questions, such as its roots.
    cache: dict[str, Any] = field(default_factory=dict)
    request_timeout: float = 60.0

    def __post_init__(self) -> None:
        self._running: dict[RequestId, asyncio.Task[None]] = {}
        self._waiting: dict[RequestId, asyncio.Future[dict[str, Any]]] = {}
        self._ids = itertools.count(1)

    # --- Receiving -------------------------------------------------------------

    async def receive(self, raw: str | bytes) -> None:
        """Take one message. Requests run on their own, so a cancellation can arrive."""
        try:
            message = parse(raw)
        except InvalidParamsError as exc:
            await self._reply_error(exc.request_id, exc)
            return
        except RpcError as exc:
            await self._reply_error(None, exc)
            return
        await self.accept(message)

    async def accept(self, message: Request | Notification | Response) -> asyncio.Task[None] | None:
        """Take a message that has been read. Returns the work, when a request started some."""
        match message:
            case Response():
                self._settle(message)
            case Notification():
                await self._notified(message)
            case Request(method="initialize"):
                # In line, so nothing that follows can overtake it.
                await self._answer(message)
            case Request() if message.id in self._running:
                await self._reply_error(
                    message.id, RpcError(INVALID_REQUEST, "this id is already in use")
                )
            case Request() if len(self._running) >= MAX_IN_FLIGHT:
                await self._reply_error(
                    message.id, RpcError(INVALID_REQUEST, "too many requests in progress")
                )
            case Request():
                task = asyncio.create_task(self._answer(message))
                self._running[message.id] = task
                task.add_done_callback(lambda _: self._running.pop(message.id, None))
                return task
        return None

    async def _notified(self, message: Notification) -> None:
        """Never answered, whatever happens. Unknown ones are ignored, as the protocol says."""
        match message.method:
            case "notifications/initialized" if self.phase is Phase.INITIALIZING:
                self.phase = Phase.READY
            case "notifications/cancelled":
                target = message.params.get("requestId")
                task = self._running.get(target) if isinstance(target, str | int) else None
                if task:
                    task.cancel()
            case "notifications/roots/list_changed":
                self.cache.pop("roots", None)

    async def _answer(self, request: Request) -> None:
        meta = request.params.get("_meta")
        token = meta.get("progressToken") if isinstance(meta, dict) else None
        exchange = Exchange(self, request.id, token if _is_id(token) else None)
        current_exchange.set(exchange)
        try:
            result = await self._dispatch(request, exchange)
        except asyncio.CancelledError:
            # The client said it no longer wants an answer, so it does not get one.
            return
        except RpcError as exc:
            await self._reply_error(request.id, exc)
        except Exception as exc:
            await self.log("error", f"{request.method} failed: {type(exc).__name__}")
            await self._reply_error(request.id, RpcError(INTERNAL_ERROR, "internal error"))
        else:
            await self.send({"jsonrpc": "2.0", "id": request.id, "result": result})

    async def _dispatch(self, request: Request, exchange: Exchange) -> Any:
        if request.method == "ping":
            return {}
        if request.method == "initialize":
            return self._initialize(request.params)
        if self.phase is not Phase.READY:
            raise RpcError(INVALID_REQUEST, f"{request.method} before the session was initialized")
        return await self.server.handle(request.method, request.params, exchange)

    def _initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        if self.phase is not Phase.NEW:
            raise RpcError(INVALID_REQUEST, "the session is already initialized")
        if not isinstance(params.get("protocolVersion"), str):
            raise RpcError(INVALID_PARAMS, "protocolVersion is required")
        capabilities, info = params.get("capabilities"), params.get("clientInfo")
        if not isinstance(capabilities, dict) or not isinstance(info, dict):
            raise RpcError(INVALID_PARAMS, "capabilities and clientInfo are required")
        self.client_capabilities, self.client_info = capabilities, info
        self.phase = Phase.INITIALIZING
        return {
            # Ours, whatever was asked for. A client that cannot speak it disconnects,
            # which is better than two sides guessing at each other's meaning.
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": self.server.capabilities,
            "serverInfo": self.server.info,
            "instructions": self.server.instructions,
        }

    async def _reply_error(self, request_id: RequestId | None, error: RpcError) -> None:
        await self.send({"jsonrpc": "2.0", "id": request_id, "error": error.body()})

    # --- Asking the client -------------------------------------------------------

    def client_can(self, capability: str, mode: str | None = None) -> bool:
        declared = self.client_capabilities.get(capability)
        if not isinstance(declared, dict):
            return False
        # An empty elicitation capability means forms, from before there were two modes.
        return mode is None or mode in declared or (mode == "form" and not declared)

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """Ask the client for something. Callers check the capability first."""
        request_id = f"s{next(self._ids)}"
        answer: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._waiting[request_id] = answer
        try:
            await self.send(
                {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
            )
            async with asyncio.timeout(self.request_timeout):
                return await answer
        except (TimeoutError, asyncio.CancelledError):
            await self.notify("notifications/cancelled", {"requestId": request_id})
            raise
        finally:
            self._waiting.pop(request_id, None)

    def _settle(self, response: Response) -> None:
        answer = self._waiting.get(response.id)
        if answer is None or answer.done():
            return  # Too late, or never asked. Either way there is nobody to tell.
        if response.error is not None:
            message = str(response.error.get("message", "refused"))[:200]
            answer.set_exception(RpcError(INTERNAL_ERROR, f"the client answered: {message}"))
        else:
            answer.set_result(response.result or {})

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        if self.phase is Phase.CLOSED:
            return
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        await self.send(message | ({"params": params} if params else {}))

    async def log(self, level: str, data: Any, logger: str = "foreman") -> None:
        """Send a log line at or above the level the client chose, with secrets masked."""
        if self.phase is Phase.READY and _LEVELS.index(level) >= _LEVELS.index(self.log_level):
            await self.notify(
                "notifications/message",
                {"level": level, "logger": logger, "data": mask_secrets(dumps(data))},
            )

    def set_log_level(self, level: Any) -> None:
        if level not in _LEVELS:
            raise RpcError(INVALID_PARAMS, f"level must be one of {', '.join(_LEVELS)}")
        self.log_level = level

    # --- Ending ------------------------------------------------------------------

    async def drain(self) -> None:
        """Let requests in progress finish."""
        await asyncio.gather(*self._running.values(), return_exceptions=True)

    async def close(self) -> None:
        self.phase = Phase.CLOSED
        for task in list(self._running.values()):
            task.cancel()
        for answer in self._waiting.values():
            answer.cancel()
        await self.drain()


_LEVELS = ("debug", "info", "notice", "warning", "error", "critical", "alert", "emergency")
