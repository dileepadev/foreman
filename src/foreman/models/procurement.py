"""Procurement domain types.

Limits live on the fields, so an invalid order cannot be constructed in the first
place. Nothing downstream re-checks that a quantity is positive.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any, Self

from pydantic import BaseModel, ConfigDict, Field, computed_field, model_validator

from foreman.core.types import Money

__all__ = [
    "BillLine",
    "ConfirmedLine",
    "Currency",
    "GoodsReceipt",
    "Invoice",
    "InvoiceLine",
    "OrderLine",
    "OrderStatus",
    "ProductionOrder",
    "PurchaseOrder",
    "ReceiptLine",
    "Shipment",
    "Supplier",
    "SupplierConfirmation",
    "SupplierStatus",
]

Currency = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
Identifier = Annotated[str, Field(min_length=1, max_length=64)]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class OrderStatus(StrEnum):
    OPEN = "OPEN"
    CONFIRMED = "CONFIRMED"
    CLOSED = "CLOSED"
    CANCELLED = "CANCELLED"


class SupplierStatus(StrEnum):
    ACTIVE = "ACTIVE"
    INACTIVE = "INACTIVE"


class OrderLine(_Frozen):
    """One item on a purchase order. The unit of decision in this system."""

    line_id: Identifier
    sku: Identifier
    description: str = Field(default="", max_length=500)
    quantity: int = Field(gt=0)
    unit_price: Money = Field(gt=0)
    promised_date: date

    @property
    def line_value(self) -> Decimal:
        return self.quantity * self.unit_price


class PurchaseOrder(_Frozen):
    po_number: Identifier
    supplier_id: Identifier
    currency: Currency
    status: OrderStatus = OrderStatus.OPEN
    lines: tuple[OrderLine, ...] = Field(min_length=1)
    contract_ref: str | None = None
    version: int = Field(default=1, ge=1)

    @model_validator(mode="before")
    @classmethod
    def _total_is_never_an_input(cls, data: Any) -> Any:
        """A saved order carries its total. It is dropped and worked out again."""
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if k != "total"}
        return data

    @model_validator(mode="after")
    def _line_ids_are_unique(self) -> Self:
        ids = [line.line_id for line in self.lines]
        if len(ids) != len(set(ids)):
            raise ValueError("line_id must be unique within a purchase order")
        return self

    @computed_field  # type: ignore[prop-decorator]
    @property
    def total(self) -> Decimal:
        return sum((line.line_value for line in self.lines), Decimal(0))

    def line(self, line_id: str) -> OrderLine | None:
        return next((line for line in self.lines if line.line_id == line_id), None)


class ConfirmedLine(_Frozen):
    """What the supplier said about one line, and how sure the reader was of it."""

    line_ref: str | None = None
    sku: str | None = None
    description: str = Field(default="", max_length=500)
    confirmed_quantity: int = Field(ge=0)
    unit_price: Money = Field(gt=0)
    promised_date: date | None = None
    remainder_date: date | None = None
    extraction_confidence: float = Field(ge=0.0, le=1.0)
    source_region: str = Field(default="", max_length=200)

    @property
    def line_value(self) -> Decimal:
        return self.confirmed_quantity * self.unit_price


class SupplierConfirmation(_Frozen):
    confirmation_id: Identifier
    po_number: Identifier
    supplier_id: Identifier
    currency: Currency
    lines: tuple[ConfirmedLine, ...]
    received_at: datetime
    source_uri: str


class ReceiptLine(_Frozen):
    line_id: Identifier
    received_quantity: int = Field(ge=0)


class GoodsReceipt(_Frozen):
    receipt_id: Identifier
    po_number: Identifier
    lines: tuple[ReceiptLine, ...] = Field(min_length=1)
    received_at: datetime


class InvoiceLine(_Frozen):
    line_id: Identifier
    quantity: int = Field(gt=0)
    unit_price: Money = Field(gt=0)


class Invoice(_Frozen):
    invoice_id: Identifier
    po_number: Identifier
    currency: Currency
    lines: tuple[InvoiceLine, ...] = Field(min_length=1)


class Supplier(_Frozen):
    """The fields a decision needs. Contact details stay in the CRM on purpose."""

    supplier_id: Identifier
    name: str
    status: SupplierStatus
    contract_ref: str | None = None


class Shipment(_Frozen):
    shipment_id: Identifier
    po_number: Identifier
    sku: Identifier
    departed: bool
    estimated_arrival: date
    delivered_quantity: int | None = Field(default=None, ge=0)


class BillLine(BaseModel):
    """One part of one assembly. An assembly can be a part of another."""

    model_config = ConfigDict(frozen=True)

    assembly: str
    component: str
    quantity: int = Field(default=1, gt=0)


class ProductionOrder(BaseModel):
    """A planned build. ``slack_days`` is how late its parts can be without moving it."""

    model_config = ConfigDict(frozen=True)

    order_no: str
    assembly: str
    starts_on: date
    slack_days: int = Field(default=0, ge=0)
    site: str
