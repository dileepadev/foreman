"""Logistics: shipments, and delivery events that arrive twice and out of order."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from foreman.connectors.base import HttpConnector, MutationResult, ensure_utc, path
from foreman.core.errors import PermanentError
from foreman.core.jsonsafe import loads
from foreman.models.procurement import Shipment
from foreman.utils.clock import Clock, SystemClock
from foreman.utils.signing import verify_webhook

__all__ = ["LogisticsConnector", "ShipmentEvent", "ShipmentInbox"]


class LogisticsConnector(HttpConnector):
    name = "logistics"

    async def get(self, resource: str, /, **params: str) -> BaseModel:
        if resource != "shipment":
            raise PermanentError(f"logistics has no resource {resource!r}")
        return self._project(await self._read(path("shipments", params["shipment_id"])))

    async def list(self, resource: str, /, **params: str) -> AsyncIterator[BaseModel]:
        if resource != "shipments":
            raise PermanentError(f"logistics cannot list {resource!r}")
        for shipment in await self.shipments(params["po_number"]):
            yield shipment

    async def shipments(self, po_number: str) -> tuple[Shipment, ...]:
        body = await self._read("/shipments", params={"OrderNo": po_number})
        return tuple(self._project(row) for row in body["Rows"])

    async def mutate(
        self, resource: str, payload: BaseModel, *, idempotency_key: str
    ) -> MutationResult:
        raise PermanentError("the logistics connector is read-only")

    @staticmethod
    def _project(row: dict[str, Any]) -> Shipment:
        # The time says nothing about where. The site does, so the zone comes from there.
        local = datetime.strptime(row["ETA"], "%d/%m/%Y %H:%M").replace(
            tzinfo=ZoneInfo(row["Site"])
        )
        return Shipment(
            shipment_id=row["ShipmentID"],
            po_number=row["OrderNo"],
            sku=row["Part"],
            departed=row["HasDeparted"] == "Y",
            estimated_arrival=local.astimezone(UTC).date(),
            delivered_quantity=row["DeliveredQty"],
        )


class ShipmentEvent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    event_id: str = Field(min_length=1, max_length=128)
    shipment_id: str
    kind: str = Field(pattern=r"^shipment\.(dispatched|delayed|delivered)$")
    occurred_at: datetime


class ShipmentInbox:
    """Receives delivery events. The sender promises at-least-once and nothing else.

    So: signature before parsing, duplicates dropped by event ID, and state decided
    by when things happened rather than by when we heard.
    """

    def __init__(self, secret: bytes, clock: Clock | None = None) -> None:
        self._secret = secret
        self._clock = clock or SystemClock()
        self._seen: set[str] = set()
        self._latest: dict[str, ShipmentEvent] = {}

    def receive(self, body: bytes, signature: str) -> bool:
        """Accept one delivery. False when it had already been received."""
        verify_webhook(self._secret, body, signature, self._clock.now())
        event = ShipmentEvent.model_validate(loads(body))
        ensure_utc(event.occurred_at)
        if event.event_id in self._seen:
            return False
        self._seen.add(event.event_id)
        current = self._latest.get(event.shipment_id)
        if current is None or event.occurred_at > current.occurred_at:
            self._latest[event.shipment_id] = event
        return True

    def status(self, shipment_id: str) -> str | None:
        event = self._latest.get(shipment_id)
        return event.kind.removeprefix("shipment.") if event else None
