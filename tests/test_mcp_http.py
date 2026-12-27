"""MCP over HTTP: sessions, streams that resume, and who may speak."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest

pytest.importorskip("jwt")
pytest.importorskip("fastapi")

from foreman.bootstrap import Foreman, build
from foreman.mcp_server.auth import ResourceServer
from foreman.mcp_server.transport.streamable_http import StreamableHttp
from foreman.models.tenancy import Principal
from foreman.utils.clock import FakeClock
from tests.identity import ISSUER, Issuer
from tests.serving import Served, listening, read_events, served

INIT = {
    "protocolVersion": "2025-11-25",
    "capabilities": {},
    "clientInfo": {"name": "test", "version": "0"},
}
BOTH = "application/json, text/event-stream"


class Peer:
    """A client that knows only HTTP and JSON."""

    def __init__(self, client: httpx.AsyncClient, **headers: str) -> None:
        self.client = client
        self.headers = {"accept": BOTH, "content-type": "application/json", **headers}
        self._next = 0

    def message(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._next += 1
        return {"jsonrpc": "2.0", "id": self._next, "method": method, "params": params or {}}

    async def post(self, body: Any, **headers: str) -> httpx.Response:
        return await self.client.post("/mcp", json=body, headers={**self.headers, **headers})

    async def open(self) -> str:
        response = await self.post(self.message("initialize", INIT))
        assert response.status_code == 200, response.text
        session_id = response.headers["mcp-session-id"]
        self.headers |= {"mcp-session-id": session_id, "mcp-protocol-version": "2025-11-25"}
        done = await self.post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert (done.status_code, done.content) == (202, b"")
        return session_id

    async def ask(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """The answer, whether it came by itself or at the end of a stream."""
        response = await self.post(self.message(method, params))
        assert response.status_code == 200, response.text
        found: dict[str, Any]
        if response.headers["content-type"].startswith("text/event-stream"):
            found = json.loads([d async for _, _, d in read_events(response)][-1])
        else:
            found = response.json()
        return found


@asynccontextmanager
async def calling(app: Foreman, **options: Any) -> AsyncIterator[httpx.AsyncClient]:
    """The transport alone, for whoever the ``x-as`` header says is calling."""

    async def authenticate(request: Any) -> Principal:
        name = request.headers.get("x-as", "buyer-1")
        return Principal(principal_id=name, tenant_id="demo", role="buyer")

    http = StreamableHttp(
        app.mcp_server(), authenticate=authenticate, allowed_origins=[], **options
    )
    async with (
        listening(http.app()) as url,
        httpx.AsyncClient(base_url=url, timeout=20) as client,
    ):
        try:
            yield client
        finally:
            await http.close()


# --- Sessions and answers ------------------------------------------------------------------


async def test_a_session_from_start_to_end() -> None:
    async with served() as s:
        peer = Peer(s.client)
        session_id = await peer.open()
        assert len(session_id) >= 43
        tools = (await peer.ask("tools/list"))["result"]["tools"]
        assert "confirm_order_line" in {t["name"] for t in tools}
        call = {"name": "get_purchase_order", "arguments": {"po_number": "PO-1001"}}
        answer = await peer.ask("tools/call", call)
        assert not answer["result"].get("isError")
        ended = await s.client.delete("/mcp", headers=peer.headers)
        assert ended.status_code == 204
        assert (await peer.post(peer.message("ping"))).status_code == 404


async def test_what_the_endpoint_refuses() -> None:
    async with served() as s:
        peer = Peer(s.client)
        assert (await peer.post(peer.message("tools/list"))).status_code == 400
        await peer.open()
        ping = peer.message("ping")
        for headers, status in (
            ({"accept": "application/json"}, 406),
            ({"content-type": "text/plain"}, 415),
            ({"mcp-protocol-version": "1999-01-01"}, 400),
            ({"mcp-session-id": "x" * 43}, 404),
            ({"origin": "https://evil.example"}, 403),
            ({"host": "evil.example"}, 401),
        ):
            assert (await peer.post(ping, **headers)).status_code == status, headers
        bad = await s.client.post("/mcp", content=b"{", headers=peer.headers)
        assert (bad.status_code, bad.json()["error"]["code"]) == (400, -32700)
        again = await peer.post(peer.message("initialize", INIT))
        assert again.status_code == 400
        assert (await s.client.put("/mcp", headers=peer.headers)).status_code == 405


async def test_progress_turns_the_answer_into_a_stream_that_can_be_resumed() -> None:
    async with calling(build(), json_within_seconds=0.0) as client:
        peer = Peer(client)
        await peer.open()
        params = {
            "name": "reconcile_orders",
            "arguments": {"po_numbers": ["PO-1001", "PO-1002", "PO-1003"]},
            "_meta": {"progressToken": "p1"},
        }
        body = peer.message("tools/call", params)
        async with client.stream("POST", "/mcp", json=body, headers=peer.headers) as response:
            assert response.headers["content-type"].startswith("text/event-stream")
            events = [e async for e in read_events(response)]
        # The first carries no message. It is only there to give an ID to come back with.
        assert events[0][2] == ""
        sent = [json.loads(data) for _, _, data in events[1:]]
        assert [m.get("method") for m in sent[:-1]] == ["notifications/progress"] * 3
        assert sent[-1]["id"] == body["id"]

        # The connection broke after the first message. The rest is still there.
        resume = {**peer.headers, "last-event-id": events[1][0]}
        async with client.stream("GET", "/mcp", headers=resume) as response:
            rest = [e async for e in read_events(response)]
        assert rest == events[2:]


async def test_work_goes_on_when_the_connection_does_not() -> None:
    app = build()
    gate = asyncio.Event()
    tool = app.registry.get("get_supplier")
    assert tool
    handler = tool.handler

    async def slow(*args: Any, **options: Any) -> Any:
        await gate.wait()
        return await handler(*args, **options)

    object.__setattr__(tool, "handler", slow)
    async with calling(app, json_within_seconds=0.0) as client:
        peer = Peer(client)
        await peer.open()
        body = peer.message(
            "tools/call", {"name": "get_supplier", "arguments": {"supplier_id": "SUP-1001"}}
        )
        async with client.stream("POST", "/mcp", json=body, headers=peer.headers) as response:
            first = await anext(read_events(response))
        gate.set()
        back = {**peer.headers, "last-event-id": first[0]}
        async with client.stream("GET", "/mcp", headers=back) as response:
            (answer,) = [json.loads(d) async for _, _, d in read_events(response)]
        assert answer["id"] == body["id"]
        assert "result" in answer


async def test_news_about_the_server_comes_on_the_listening_stream() -> None:
    from foreman.connectors.mocks.base import Fault

    app = build()
    async with calling(app) as client:
        peer = Peer(client)
        await peer.open()
        async with client.stream("GET", "/mcp", headers=peer.headers) as listening_to:
            events = read_events(listening_to)
            await anext(events)
            second = await client.get("/mcp", headers=peer.headers)
            assert second.status_code == 409
            app.mocks.crm.faults.append(Fault(kind="status", status=503, times=1000))
            call = {"name": "get_supplier", "arguments": {"supplier_id": "SUP-1001"}}
            for _ in range(6):
                await peer.ask("tools/call", call)
            async with asyncio.timeout(10):
                news = json.loads((await anext(events))[2])
            assert news["method"] == "notifications/tools/list_changed"


async def test_sessions_are_limited_and_do_not_live_for_ever() -> None:
    clock = FakeClock()
    app = build(clock=clock)
    async with calling(app, clock=clock, idle_seconds=60, max_sessions_per_caller=2) as client:
        first, second, third = (Peer(client) for _ in range(3))
        await first.open()
        await second.open()
        refused = await third.post(third.message("initialize", INIT))
        assert refused.status_code == 429
        await Peer(client, **{"x-as": "buyer-2"}).open()
        clock.advance(61)
        assert (await first.post(first.message("ping"))).status_code == 404
        await third.open()


async def test_stopping_the_server_does_not_wait_for_a_listener() -> None:
    async with httpx.AsyncClient(timeout=20) as client:
        async with asyncio.timeout(8):
            async with served() as s:
                peer = Peer(s.client)
                await peer.open()
                request = client.build_request("GET", f"{s.url}/mcp", headers=peer.headers)
                response = await client.send(request, stream=True)
                assert response.status_code == 200
        await response.aclose()


# --- The official client ---------------------------------------------------------------------


@asynccontextmanager
async def official(url: str, token: str | None = None) -> AsyncIterator[Any]:
    httpx2 = pytest.importorskip("httpx2")
    pytest.importorskip("mcp")
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    headers = {"authorization": f"Bearer {token}"} if token else {}
    async with (
        httpx2.AsyncClient(headers=headers) as http,
        streamable_http_client(f"{url}/mcp", http_client=http) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        yield session


async def test_the_official_client_works_over_http() -> None:
    async with served() as s, official(s.url) as session:
        tools = await session.list_tools()
        assert "get_purchase_order" in {t.name for t in tools.tools}
        heard: list[float] = []

        async def progress(done: float, total: float | None, message: str | None) -> None:
            heard.append(done)

        result = await session.call_tool(
            "reconcile_orders",
            {"po_numbers": ["PO-1001", "PO-1002"]},
            progress_callback=progress,
        )
        assert not result.is_error
        assert len(heard) == 2
        text = (await session.read_resource("erp://purchase-orders/PO-1001")).contents[0].text
        assert "PO-1001" in text


# --- Authorization ---------------------------------------------------------------------------


@asynccontextmanager
async def guarded(issuer: Issuer, app: Foreman | None = None) -> AsyncIterator[Served]:
    async with (
        issuer.published() as jwks,
        served(
            app,
            auth_required=True,
            oauth_issuer=ISSUER,
            oauth_audience="https://foreman.example",
            oauth_jwks_url=jwks,
            mcp_resource_url="https://foreman.example/mcp",
        ) as s,
    ):
        yield s


def token_for_mcp(issuer: Issuer, **changes: Any) -> str:
    return issuer.token(**({"aud": "https://foreman.example/mcp"} | changes))


async def test_a_client_is_told_where_to_get_a_token() -> None:
    issuer = Issuer()
    async with guarded(issuer) as s:
        peer = Peer(s.client)
        refused = await peer.post(peer.message("initialize", INIT))
        assert refused.status_code == 401
        challenge = refused.headers["www-authenticate"]
        where = "https://foreman.example/.well-known/oauth-protected-resource/mcp"
        assert f'resource_metadata="{where}"' in challenge
        assert 'scope="read:orders"' in challenge
        for path in ("", "/mcp"):
            found = await s.client.get(f"/.well-known/oauth-protected-resource{path}")
            metadata = found.json()
            assert metadata["resource"] == "https://foreman.example/mcp"
            assert metadata["authorization_servers"] == [ISSUER]
            assert "write:orders" in metadata["scopes_supported"]


async def test_gate_only_a_token_made_for_this_server_opens_it() -> None:
    issuer = Issuer()
    async with guarded(issuer) as s:
        for token in (
            issuer.token(),  # Good for the API next door, and not for this.
            token_for_mcp(issuer, exp=1),
            token_for_mcp(Issuer()),
            "fmn_live_" + "a" * 43,
        ):
            peer = Peer(s.client, authorization=f"Bearer {token}")
            refused = await peer.post(peer.message("initialize", INIT))
            assert refused.status_code == 401
            assert 'error="invalid_token"' in refused.headers["www-authenticate"]
        assert s.app.deps.audit.find(action="mcp:authenticate", reason="InvalidAudienceError")
        async with official(s.url, token_for_mcp(issuer)) as session:
            assert (await session.list_tools()).tools


async def test_a_narrow_token_is_asked_to_come_back_wider() -> None:
    issuer = Issuer()
    async with guarded(issuer) as s:
        peer = Peer(s.client)
        token = token_for_mcp(issuer, scope="read:orders")
        peer.headers["authorization"] = f"Bearer {token}"
        await peer.open()
        call = {"name": "get_supplier", "arguments": {"supplier_id": "SUP-1001"}}
        refused = await peer.post(peer.message("tools/call", call))
        assert refused.status_code == 403
        challenge = refused.headers["www-authenticate"]
        assert 'error="insufficient_scope"' in challenge
        assert 'scope="read:orders read:suppliers"' in challenge
        assert s.app.deps.audit.find(action="mcp:scope", decision="denied")

        # No token helps a viewer write, so it gets an answer and not a chase.
        viewer = Peer(s.client)
        token = token_for_mcp(issuer, sub="viewer-1", role="viewer")
        viewer.headers["authorization"] = f"Bearer {token}"
        await viewer.open()
        escalate = {"name": "confirm_order_line", "arguments": {}}
        answer = await viewer.post(viewer.message("tools/call", escalate))
        assert answer.status_code == 200
        assert "error" in answer.json() or answer.json()["result"]["isError"]


def test_a_resource_server_cannot_be_set_up_for_somebody_elses_tokens() -> None:
    with pytest.raises(ValueError, match="audience"):
        ResourceServer(
            resource_url="https://foreman.example/mcp", validator=Issuer().validator("https://x")
        )


async def test_without_an_issuer_the_endpoint_is_off() -> None:
    async with served(auth_required=True) as s:
        assert (await s.client.post("/mcp", json={})).status_code == 404
