"""The real service on a real port, for tests about streams and connections."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx
import uvicorn
from sse_starlette.sse import AppStatus

from foreman.api.context import Service
from foreman.api.main import create_app
from foreman.bootstrap import Foreman, build
from foreman.core.config import Settings


@dataclass
class Served:
    url: str
    client: httpx.AsyncClient
    app: Foreman
    service: Service

    async def start(self, number: str = "1001", **headers: str) -> dict[str, Any]:
        body = {"po_number": f"PO-{number}", "confirmation_id": f"C-{number}"}
        response = await self.client.post("/runs", json=body, headers=headers)
        assert response.status_code in (200, 202), response.text
        found: dict[str, Any] = response.json()
        return found

    async def events(self, run_id: str, **headers: str) -> list[tuple[str, str, str]]:
        """``(id, event, data)`` until the stream ends."""
        async with self.client.stream("GET", f"/runs/{run_id}/events", headers=headers) as r:
            assert r.status_code == 200, await r.aread()
            return [e async for e in read_events(r)]

    async def finished(self, number: str = "1001") -> dict[str, Any]:
        started = await self.start(number)
        await self.events(started["run_id"])
        found: dict[str, Any] = (await self.client.get(started["url"])).json()
        return found


async def read_events(response: httpx.Response) -> AsyncIterator[tuple[str, str, str]]:
    fields: dict[str, str] = {}
    async for line in response.aiter_lines():
        if line:
            name, _, value = line.partition(":")
            fields[name] = value.removeprefix(" ")
        elif "data" in fields:
            yield fields.get("id", ""), fields.get("event", ""), fields["data"]
            fields = {}
        else:
            fields = {}


@asynccontextmanager
async def listening(app: Any) -> AsyncIterator[str]:
    """An ASGI app on a free port of this machine. Gives its address."""
    # The library remembers, for the whole process, that a server was told to stop. A real
    # process has one server. This one has had others.
    AppStatus.should_exit = False
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error"))
    running = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
        if running.done():
            running.result()
    try:
        yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    finally:
        server.should_exit = True
        await running


@asynccontextmanager
async def served(
    app: Foreman | None = None, *, headers: dict[str, str] | None = None, **settings: Any
) -> AsyncIterator[Served]:
    app = app or build()
    options = Settings(_env_file=None, **settings)  # type: ignore[call-arg]
    web = create_app(app, options, upkeep_seconds=0.05)
    async with (
        listening(web) as url,
        httpx.AsyncClient(base_url=url, headers=headers, timeout=20) as client,
    ):
        yield Served(url, client, app, web.state.service)
