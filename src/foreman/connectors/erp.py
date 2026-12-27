"""ERP: orders, receipts, invoices. A service account, cursors and per-line locking."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from foreman.connectors.base import HttpConnector, MutationResult, minor_units, path
from foreman.core.errors import PermanentError
from foreman.core.types import Money
from foreman.models.procurement import (
    BillLine,
    GoodsReceipt,
    Invoice,
    InvoiceLine,
    OrderLine,
    OrderStatus,
    ProductionOrder,
    PurchaseOrder,
    ReceiptLine,
)
from foreman.utils.pagination import Page, paginate

__all__ = ["ErpConnector", "LineConfirmation", "LineRecord", "SuppressedErp"]

_STATUS = {
    "O": OrderStatus.OPEN,
    "C": OrderStatus.CONFIRMED,
    "X": OrderStatus.CLOSED,
    "Z": OrderStatus.CANCELLED,
}


class LineConfirmation(BaseModel):
    """The payload of the one write this system exists to make."""

    model_config = ConfigDict(frozen=True)

    po_number: str
    line_id: str
    quantity: int = Field(gt=0)
    unit_price: Money = Field(gt=0)
    #: The line version the decision was based on. The ERP refuses a stale one.
    line_version: int = Field(ge=1)


class LineRecord(BaseModel):
    """A line as the ERP holds it now, including anything already confirmed."""

    model_config = ConfigDict(frozen=True)

    line: OrderLine
    version: int
    confirmed_quantity: int | None = None
    confirmed_price: Money | None = None
    confirmation_no: str | None = None


def _date(text: str) -> Any:
    return datetime.strptime(text, "%Y%m%d").date()


class ErpConnector(HttpConnector):
    name = "erp"

    async def get(self, resource: str, /, **params: str) -> BaseModel:
        match resource:
            case "order":
                return await self.order(params["po_number"])
            case "receipt":
                return await self.receipt(params["po_number"])
            case "invoice":
                return await self.invoice(params["po_number"])
            case _:
                raise PermanentError(f"erp has no resource {resource!r}")

    async def list(self, resource: str, /, **params: str) -> AsyncIterator[BaseModel]:
        if resource != "orders":
            raise PermanentError(f"erp cannot list {resource!r}")
        async for order in self.orders():
            yield order

    async def order(self, po_number: str, *, fresh: bool = False) -> PurchaseOrder:
        return self._project(await self._read(path("orders", po_number), fresh=fresh))

    async def orders(self) -> AsyncIterator[PurchaseOrder]:
        async def fetch(cursor: str | None) -> Page[PurchaseOrder]:
            params = {"limit": "5", **({"cursor": cursor} if cursor else {})}
            body, _ = await self._request("GET", "/orders", params=params)
            return Page(
                items=[self._project(r) for r in body["records"]], next_cursor=body["nextCursor"]
            )

        async for order in paginate(fetch):
            yield order

    async def line_record(self, po_number: str, line_id: str) -> LineRecord:
        """The line right now. Always read from the source, because a write follows."""
        body = await self._read(path("orders", po_number), fresh=True)
        raw = next((r for r in body["lineItems"] if r["lineNo"] == line_id), None)
        line = self._project(body).line(line_id)
        if raw is None or line is None:
            raise PermanentError(f"HTTP 404: {po_number} has no line {line_id}")
        price = raw["confirmedPrice"]
        return LineRecord(
            line=line,
            version=int(raw["lineVersion"]),
            confirmed_quantity=raw["confirmedQty"],
            confirmed_price=minor_units(price) if price is not None else None,
            confirmation_no=raw["confirmationNo"],
        )

    async def confirmed_as(self, po_number: str, line_id: str) -> str | None:
        """The number a line was confirmed under, or nothing when it was not."""
        return (await self.line_record(po_number, line_id)).confirmation_no

    async def receipt(self, po_number: str) -> GoodsReceipt:
        body = await self._read(path("orders", po_number, "receipt"))
        return GoodsReceipt(
            receipt_id=body["grNumber"],
            po_number=body["poNumber"],
            received_at=body["postedAt"],
            lines=tuple(
                ReceiptLine(line_id=i["lineNo"], received_quantity=i["grQty"])
                for i in body["items"]
            ),
        )

    async def invoice(self, po_number: str) -> Invoice:
        body = await self._read(path("orders", po_number, "invoice"))
        return Invoice(
            invoice_id=body["invoiceNo"],
            po_number=body["poNumber"],
            currency=body["currencyCode"],
            lines=tuple(
                InvoiceLine(
                    line_id=i["lineNo"],
                    quantity=i["billedQty"],
                    unit_price=minor_units(i["unitPrice"]),
                )
                for i in body["items"]
            ),
        )

    async def bill_of_materials(self) -> tuple[BillLine, ...]:
        body = await self._read("/structures")
        return tuple(
            BillLine(
                assembly=i["parentMaterial"],
                component=i["componentMaterial"],
                quantity=i["componentQty"],
            )
            for i in body["items"]
        )

    async def production_orders(self) -> tuple[ProductionOrder, ...]:
        body = await self._read("/production-orders")
        return tuple(
            ProductionOrder(
                order_no=i["prodOrderNo"],
                assembly=i["materialNo"],
                starts_on=_date(i["basicStart"]),
                slack_days=i["floatBeforeProduction"],
                site=i["plant"],
            )
            for i in body["items"]
        )

    async def mutate(
        self, resource: str, payload: BaseModel, *, idempotency_key: str
    ) -> MutationResult:
        if resource != "line_confirmation" or not isinstance(payload, LineConfirmation):
            raise PermanentError(f"erp cannot write {resource!r}")
        try:
            body, response = await self._request(
                "POST",
                path("orders", payload.po_number, "lines", payload.line_id, "confirm"),
                json={
                    "confirmedQty": payload.quantity,
                    "unitPrice": payload.unit_price * Decimal(100),
                },
                headers={
                    "Idempotency-Key": idempotency_key,
                    "If-Match": str(payload.line_version),
                },
            )
        finally:
            # Even a failed write may have landed, so what was cached is no longer known.
            self._forget()
        return MutationResult(
            reference=str(body["confirmationNo"]),
            replayed=response.headers.get("idempotent-replay") == "true",
        )

    @staticmethod
    def _project(body: dict[str, Any]) -> PurchaseOrder:
        return PurchaseOrder(
            po_number=body["poNumber"],
            supplier_id=body["vendorNo"],
            currency=body["currencyCode"],
            status=_STATUS[body["docStatus"]],
            contract_ref=body["contractNo"],
            version=body["docVersion"],
            lines=tuple(
                OrderLine(
                    line_id=raw["lineNo"],
                    sku=raw["materialNo"],
                    description=raw["shortText"],
                    quantity=raw["orderQty"],
                    unit_price=minor_units(raw["unitPrice"]) / raw["priceUnit"],
                    promised_date=_date(raw["deliveryDate"]),
                )
                for raw in body["lineItems"]
            ),
        )


class SuppressedErp(ErpConnector):
    """The same ERP, read for real and never written to.

    Suppressing the write here, below every check, means a shadow run meets the same
    refusals a live one would. And it has no way to write, rather than a flag that
    says it should not.
    """

    def __init__(self, real: ErpConnector) -> None:
        self.__dict__.update(real.__dict__)
        self.suppressed: list[LineConfirmation] = []

    async def mutate(
        self, resource: str, payload: BaseModel, *, idempotency_key: str
    ) -> MutationResult:
        if resource != "line_confirmation" or not isinstance(payload, LineConfirmation):
            raise PermanentError(f"erp cannot write {resource!r}")
        self.suppressed.append(payload)
        return MutationResult(reference=f"SHADOW-{len(self.suppressed)}", replayed=False)
