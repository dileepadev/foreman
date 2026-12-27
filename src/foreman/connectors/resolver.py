"""Which system is right, decided field by field, with every disagreement kept.

The resolver reports disagreement. The rules engine decides what it means. The
moment one of them picked a winner without saying so, the audit trail would be
fiction.

See ``docs/integration.md`` section 4.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal

from pydantic import BaseModel, ConfigDict

from foreman.models.decisions import SourceConflict
from foreman.models.procurement import (
    GoodsReceipt,
    PurchaseOrder,
    Shipment,
    Supplier,
)

__all__ = [
    "AUTHORITY",
    "Resolved",
    "resolve_contract_ref",
    "resolve_promised_date",
    "resolve_received_quantity",
    "resolve_supplier_status",
    "resolve_unit_price",
]

#: Field to (authority, second opinion).
AUTHORITY: dict[str, tuple[str, str | None]] = {
    "unit_price": ("erp", "portal"),
    "confirmed_quantity": ("portal", "erp"),
    "promised_date": ("portal", "logistics"),
    "contract_ref": ("crm", "erp"),
    "received_quantity": ("erp", "logistics"),
    "supplier_status": ("crm", None),
}


class Resolved[T](BaseModel):
    """A value, where it came from, and who disagreed."""

    model_config = ConfigDict(frozen=True)

    value: T
    source: str
    conflicts: tuple[SourceConflict, ...] = ()
    confidence: float = 1.0


def _conflict(field: str, entity: str, value: object, other: object) -> SourceConflict:
    authority, second = AUTHORITY[field]
    return SourceConflict(
        field=field,
        entity=entity,
        authority=authority,
        authority_value=str(value),
        other=second or "",
        other_value=str(other),
    )


def resolve_unit_price(
    entity: str, erp_price: Decimal, portal_price: Decimal | None
) -> Resolved[Decimal]:
    """The price we are committed to. The ERP holds the contract, so it wins, out loud."""
    if portal_price is None or portal_price == erp_price:
        return Resolved(value=erp_price, source="erp")
    return Resolved(
        value=erp_price,
        source="erp",
        conflicts=(_conflict("unit_price", entity, erp_price, portal_price),),
        confidence=0.5,
    )


def resolve_promised_date(
    entity: str, portal_date: date | None, shipments: Sequence[Shipment]
) -> Resolved[date | None]:
    """The supplier's date, unless goods already on the move say it will be later."""
    departed = [s.estimated_arrival for s in shipments if s.departed]
    if not departed:
        return Resolved(value=portal_date, source="portal")
    latest = max(departed)
    if portal_date is None:
        return Resolved(value=latest, source="logistics")
    if latest <= portal_date:
        return Resolved(value=portal_date, source="portal")
    return Resolved(
        value=latest,
        source="logistics",
        conflicts=(_conflict("promised_date", entity, portal_date, latest),),
        confidence=0.8,
    )


def resolve_contract_ref(supplier: Supplier, order: PurchaseOrder) -> Resolved[str | None]:
    """The CRM alone says whether a contract is live. An order may quote a dead one."""
    value = supplier.contract_ref
    conflicts: tuple[SourceConflict, ...] = ()
    if order.contract_ref is not None and order.contract_ref != value:
        conflicts = (_conflict("contract_ref", order.po_number, value, order.contract_ref),)
    return Resolved(value=value, source="crm", conflicts=conflicts)


def resolve_supplier_status(supplier: Supplier) -> Resolved[str]:
    return Resolved(value=supplier.status.value, source="crm")


def resolve_received_quantity(
    entity: str, receipt: GoodsReceipt | None, shipments: Sequence[Shipment], line_id: str
) -> Resolved[int | None]:
    """What the warehouse booked in, against what the carrier says it delivered."""
    booked = None
    if receipt is not None:
        booked = sum(r.received_quantity for r in receipt.lines if r.line_id == line_id)
    delivered = [s.delivered_quantity for s in shipments if s.delivered_quantity is not None]
    if booked is None or not delivered or sum(delivered) == booked:
        return Resolved(value=booked, source="erp")
    return Resolved(
        value=booked,
        source="erp",
        conflicts=(_conflict("received_quantity", entity, booked, sum(delivered)),),
        confidence=0.5,
    )
