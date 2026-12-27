"""Mock procurement portal: string prices in the supplier's locale, strict limits, lagging reads."""

from __future__ import annotations

import secrets
from collections.abc import Callable
from decimal import Decimal

import httpx

from foreman.connectors.mocks.base import MockSystem, reply, segments
from foreman.connectors.mocks.world import World

__all__ = ["MockPortal"]


def _german(amount: Decimal) -> str:
    text = f"{amount:,.4f}".rstrip("0")
    whole, _, fraction = text.partition(".")
    return f"{whole.replace(',', '.')},{fraction.ljust(2, '0')}"


class MockPortal(MockSystem):
    host = "portal"

    def __init__(
        self,
        world: World,
        keys: set[str],
        monotonic: Callable[[], float],
        *,
        requests_per_minute: int = 600,
        stale_reads: int = 1,
    ) -> None:
        super().__init__()
        self.world = world
        self.keys = keys
        self._monotonic = monotonic
        self._limit = requests_per_minute
        self._window: list[float] = []
        self._stale_reads = stale_reads
        self._status: dict[str, str] = {}
        self._lag: dict[str, int] = {}
        self._seen_keys: set[str] = set()

    def route(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return reply(200, {"status": "ok"})
        given = request.headers.get("x-api-key", "")
        if not any(secrets.compare_digest(given, key) for key in self.keys):
            return reply(401, {"message": "unknown key"})
        now = self._monotonic()
        self._window = [t for t in self._window if now - t < 60]
        if len(self._window) >= self._limit:
            wait = 60 - (now - self._window[0])
            return reply(429, {"message": "slow down"}, {"retry-after": f"{wait:.0f}"})
        self._window.append(now)
        match (request.method, segments(request)):
            case ("GET", ["confirmations", cid]) if cid in self.world.confirmations:
                return reply(200, self._confirmation(cid))
            case ("POST", ["confirmations", cid, "acknowledge"]) if cid in self.world.confirmations:
                key = request.headers.get("idempotency-key", "")
                replayed = key in self._seen_keys
                self._seen_keys.add(key)
                if not replayed:
                    self._status[cid] = "ACKNOWLEDGED"
                    self._lag[cid] = self._stale_reads
                return reply(202, {"reference": f"ACK-{cid}", "replayed": replayed})
            case ("GET", ["price-list", supplier_id, part]):
                return self._price(supplier_id, part)
            case _:
                return reply(404, {"message": "not found"})

    def _confirmation(self, cid: str) -> dict[str, object]:
        seed = self.world.confirmations[cid]
        status = self._status.get(cid, "RECEIVED")
        if self._lag.get(cid, 0) > 0:
            # Accepted, but not visible yet. Eventual consistency, on purpose.
            self._lag[cid] -= 1
            status = "RECEIVED"
        return {
            "confirmation_id": cid,
            "po_ref": seed.po_number,
            "supplier_code": seed.supplier_id,
            "currency": seed.currency,
            "received": seed.received_at.isoformat(),
            "state": status,
            "document": {"mime": seed.media_type, "body": seed.body},
        }

    def _price(self, supplier_id: str, part: str) -> httpx.Response:
        listed = self.world.price_list.get((supplier_id, part))
        currency = "GBP"
        if listed is None:
            for order in self.world.orders.values():
                for line in order.lines:
                    if order.supplier_id == supplier_id and line.sku == part:
                        listed, currency = line.unit_price, order.currency
        if listed is None:
            return reply(404, {"message": "not listed"})
        return reply(
            200,
            {
                "part": part,
                "unit_price": _german(listed),
                "locale": "de_DE",
                "currency": currency,
            },
        )
