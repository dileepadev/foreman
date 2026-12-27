"""The facts the mock systems are built from, in domain terms.

Each mock system turns these into its own awkward dialect. Keeping one set of
facts means a disagreement between systems is always deliberate.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from foreman.models.procurement import (
    BillLine,
    GoodsReceipt,
    Invoice,
    ProductionOrder,
    PurchaseOrder,
    Shipment,
    Supplier,
)

__all__ = ["ConfirmationSeed", "Contact", "World"]


@dataclass(frozen=True)
class Contact:
    name: str
    email: str
    phone: str


@dataclass(frozen=True)
class ConfirmationSeed:
    """A supplier's document as the portal received it."""

    confirmation_id: str
    po_number: str
    supplier_id: str
    currency: str
    received_at: datetime
    body: str
    media_type: str = "text/plain"


@dataclass
class World:
    orders: dict[str, PurchaseOrder] = field(default_factory=dict)
    suppliers: dict[str, Supplier] = field(default_factory=dict)
    contacts: dict[str, Contact] = field(default_factory=dict)
    confirmations: dict[str, ConfirmationSeed] = field(default_factory=dict)
    #: (supplier, part) to the portal's list price. Absent means it agrees with the order.
    price_list: dict[tuple[str, str], Decimal] = field(default_factory=dict)
    shipments: list[Shipment] = field(default_factory=list)
    receipts: dict[str, GoodsReceipt] = field(default_factory=dict)
    invoices: dict[str, Invoice] = field(default_factory=dict)
    bill: list[BillLine] = field(default_factory=list)
    builds: list[ProductionOrder] = field(default_factory=list)
    #: Contracts that were withdrawn but that the CRM still returns.
    deleted_contracts: set[str] = field(default_factory=set)

    def merge(self, other: World) -> None:
        self.orders |= other.orders
        self.suppliers |= other.suppliers
        self.contacts |= other.contacts
        self.confirmations |= other.confirmations
        self.price_list |= other.price_list
        self.shipments += other.shipments
        self.receipts |= other.receipts
        self.invoices |= other.invoices
        self.bill += other.bill
        self.builds += other.builds
        self.deleted_contracts |= other.deleted_contracts
