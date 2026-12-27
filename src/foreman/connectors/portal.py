"""Procurement portal: confirmations and list prices. An API key and a tight rate limit."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime

from pydantic import BaseModel, ConfigDict

from foreman.connectors.base import HttpConnector, MutationResult, localised_amount, path
from foreman.core.errors import PermanentError
from foreman.core.types import Money

__all__ = ["ConfirmationDocument", "ListPrice", "PortalConnector"]


class ConfirmationDocument(BaseModel):
    """A supplier's document, unread. The body is untrusted text and stays marked as such."""

    model_config = ConfigDict(frozen=True)

    confirmation_id: str
    po_number: str
    supplier_id: str
    currency: str
    received_at: datetime
    state: str
    media_type: str
    body: str


class ListPrice(BaseModel):
    model_config = ConfigDict(frozen=True)

    sku: str
    unit_price: Money
    currency: str


class Acknowledgement(BaseModel):
    confirmation_id: str


class PortalConnector(HttpConnector):
    name = "portal"

    async def get(self, resource: str, /, **params: str) -> BaseModel:
        match resource:
            case "confirmation":
                return await self.confirmation(params["confirmation_id"])
            case "price":
                return await self.list_price(params["supplier_id"], params["sku"])
            case _:
                raise PermanentError(f"portal has no resource {resource!r}")

    def list(self, resource: str, /, **params: str) -> AsyncIterator[BaseModel]:
        raise PermanentError(f"portal cannot list {resource!r}")

    async def confirmation(
        self, confirmation_id: str, *, fresh: bool = False
    ) -> ConfirmationDocument:
        body = await self._read(path("confirmations", confirmation_id), fresh=fresh)
        return ConfirmationDocument(
            confirmation_id=body["confirmation_id"],
            po_number=body["po_ref"],
            supplier_id=body["supplier_code"],
            currency=body["currency"],
            received_at=body["received"],
            state=body["state"],
            media_type=body["document"]["mime"],
            body=body["document"]["body"],
        )

    async def list_price(self, supplier_id: str, sku: str) -> ListPrice:
        body = await self._read(path("price-list", supplier_id, sku))
        return ListPrice(
            sku=body["part"],
            unit_price=localised_amount(body["unit_price"], body["locale"]),
            currency=body["currency"],
        )

    async def acknowledge(self, confirmation_id: str, *, idempotency_key: str) -> MutationResult:
        return await self.mutate(
            "acknowledgement",
            Acknowledgement(confirmation_id=confirmation_id),
            idempotency_key=idempotency_key,
        )

    async def mutate(
        self, resource: str, payload: BaseModel, *, idempotency_key: str
    ) -> MutationResult:
        if resource != "acknowledgement" or not isinstance(payload, Acknowledgement):
            raise PermanentError(f"portal cannot write {resource!r}")
        url = path("confirmations", payload.confirmation_id, "acknowledge")
        body, _ = await self._request("POST", url, headers={"Idempotency-Key": idempotency_key})
        self._forget()
        return MutationResult(reference=body["reference"], replayed=body["replayed"])

    async def wait_until(self, confirmation_id: str, state: str, *, attempts: int = 5) -> bool:
        """Poll until a write becomes visible. The portal accepts before it shows."""
        for attempt in range(attempts):
            if (await self.confirmation(confirmation_id, fresh=True)).state == state:
                return True
            await self._clock.sleep(0.2 * 2**attempt)
        return False
