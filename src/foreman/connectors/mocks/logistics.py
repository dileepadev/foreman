"""Mock logistics: a one-use refresh token, and local times that do not say where."""

from __future__ import annotations

import secrets
from collections.abc import Callable
from urllib.parse import parse_qs

import httpx

from foreman.connectors.mocks.base import MockSystem, reply, segments
from foreman.connectors.mocks.world import World

__all__ = ["MockLogistics"]


class MockLogistics(MockSystem):
    host = "logistics"

    def __init__(
        self,
        world: World,
        refresh_token: str,
        monotonic: Callable[[], float],
        *,
        token_seconds: int = 120,
    ) -> None:
        super().__init__()
        self.world = world
        self._refresh_token = refresh_token
        self._monotonic = monotonic
        self._token_seconds = token_seconds
        self._access: dict[str, float] = {}
        self.refreshes = 0

    def expire_all(self) -> None:
        self._access.clear()

    def route(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return reply(200, {"Status": "Running"})
        if (request.method, request.url.path) == ("POST", "/oauth/refresh"):
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            if not secrets.compare_digest(form.get("refresh_token", ""), self._refresh_token):
                # A used token came back. Treat it as stolen, as real providers do.
                self._access.clear()
                return reply(400, {"error": "invalid_grant"})
            self.refreshes += 1
            self._refresh_token = secrets.token_urlsafe(24)
            token = secrets.token_urlsafe(24)
            self._access = {token: self._monotonic() + self._token_seconds}
            return reply(
                200,
                {
                    "access_token": token,
                    "refresh_token": self._refresh_token,
                    "expires_in": self._token_seconds,
                },
            )
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        if self._monotonic() >= self._access.get(token, 0.0):
            return reply(401, {"error": "expired"})
        match segments(request):
            case ["shipments"]:
                po = request.url.params.get("OrderNo", "")
                rows = [self._row(s.shipment_id) for s in self.world.shipments if s.po_number == po]
                return reply(200, {"Rows": rows})
            case ["shipments", shipment_id]:
                if any(s.shipment_id == shipment_id for s in self.world.shipments):
                    return reply(200, self._row(shipment_id))
        return reply(404, {"error": "not found"})

    def _row(self, shipment_id: str) -> dict[str, object]:
        s = next(s for s in self.world.shipments if s.shipment_id == shipment_id)
        return {
            "ShipmentID": s.shipment_id,
            "OrderNo": s.po_number,
            "Part": s.sku,
            "HasDeparted": "Y" if s.departed else "N",
            "ETA": s.estimated_arrival.strftime("%d/%m/%Y 14:00"),
            "Site": "Europe/Berlin",
            "DeliveredQty": s.delivered_quantity,
            "Carrier": "CARRIER-01",
        }
