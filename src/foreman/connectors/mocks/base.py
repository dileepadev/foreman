"""An HTTP server in a function, with faults on request.

The connectors talk to these through ``httpx``, so timeouts, 429s and lost replies
take the real code path. A mock that returned Python objects would test nothing.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import unquote

import httpx

from foreman.core.jsonsafe import dumps

__all__ = ["Fault", "MockSystem", "reply"]


@dataclass
class Fault:
    """Something that goes wrong the next ``times`` times a request matches."""

    kind: Literal["status", "timeout", "drop_response", "malformed", "slow"]
    path_contains: str = ""
    method: str | None = None
    status: int = 503
    retry_after: str | None = None
    delay_seconds: float = 0.0
    times: int = 1

    def matches(self, request: httpx.Request) -> bool:
        return (
            self.times > 0
            and self.path_contains in request.url.path
            and self.method in (None, request.method)
        )


def reply(status: int, body: Any = None, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(
        status,
        content=dumps(body if body is not None else {}).encode(),
        headers={"content-type": "application/json", **(headers or {})},
    )


class MockSystem:
    host = "mock"

    def __init__(self) -> None:
        self.faults: list[Fault] = []
        self.requests: list[tuple[str, str]] = []

    def route(self, request: httpx.Request) -> httpx.Response:
        raise NotImplementedError

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, request.url.path))
        fault = next((f for f in self.faults if f.matches(request)), None)
        if fault is None:
            return self.route(request)
        fault.times -= 1
        match fault.kind:
            case "status":
                headers = {"retry-after": fault.retry_after} if fault.retry_after else {}
                return reply(fault.status, {"error": "injected fault"}, headers)
            case "timeout":
                raise httpx.ReadTimeout("injected timeout", request=request)
            case "drop_response":
                # The work is done and the caller never hears about it.
                self.route(request)
                raise httpx.ReadTimeout("injected lost response", request=request)
            case "malformed":
                return httpx.Response(200, content=b'{"truncated": ')
            case "slow":
                await asyncio.sleep(fault.delay_seconds)
                return self.route(request)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(self._handle), base_url=f"https://{self.host}.mock.test"
        )

    def count(self, method: str, path_contains: str = "") -> int:
        return sum(1 for m, p in self.requests if m == method and path_contains in p)


def segments(request: httpx.Request) -> list[str]:
    """The path in parts. Split before decoding, so an encoded slash stays in its part."""
    raw = request.url.raw_path.decode("ascii").partition("?")[0]
    return [unquote(part) for part in raw.split("/") if part]


Clocked = Callable[[], float]
