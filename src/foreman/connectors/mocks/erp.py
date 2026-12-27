"""Mock ERP: camelCase, prices as floats in minor units, thirty fields where six matter."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from foreman.connectors.mocks.base import MockSystem, reply, segments
from foreman.connectors.mocks.world import World
from foreman.core.jsonsafe import loads
from foreman.models.procurement import OrderLine, OrderStatus, PurchaseOrder
from foreman.utils.signing import verify_assertion

__all__ = ["ErpLedger", "LedgerEntry", "MockErp"]


class LedgerEntry(dict[str, Any]):
    """A confirmation as the ledger holds it."""


class ErpLedger:
    """What has actually been written. The number the duplicate-write tests count.

    Kept in SQLite when a path is given, so a write made by one process is still
    there when another resumes the run.
    """

    def __init__(self, path: Path | str | None = None) -> None:
        self._path = str(path) if path else None
        self.entries: dict[str, LedgerEntry] = {}
        if self._path:
            with closing(sqlite3.connect(self._path, timeout=10)) as db, db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS mock_erp_ledger"
                    " (key TEXT PRIMARY KEY, po TEXT, line TEXT, qty INTEGER, price TEXT, no TEXT)"
                )
                rows = db.execute("SELECT key, po, line, qty, price, no FROM mock_erp_ledger")
                for key, po, line, qty, price, number in rows:
                    self.entries[key] = LedgerEntry(
                        po=po, line=line, qty=qty, price=price, no=number
                    )

    def add(self, key: str, po: str, line: str, qty: int, price: str) -> LedgerEntry:
        entry = LedgerEntry(po=po, line=line, qty=qty, price=price, no=f"CNF-{po}-{line}")
        self.entries[key] = entry
        if self._path:
            with closing(sqlite3.connect(self._path, timeout=10)) as db, db:
                db.execute(
                    "INSERT OR IGNORE INTO mock_erp_ledger VALUES (?, ?, ?, ?, ?, ?)",
                    (key, po, line, qty, price, entry["no"]),
                )
        return entry

    def for_line(self, po: str, line: str) -> LedgerEntry | None:
        return next((e for e in self.entries.values() if e["po"] == po and e["line"] == line), None)

    def for_order(self, po: str) -> list[LedgerEntry]:
        return [e for e in self.entries.values() if e["po"] == po]


_STATUS = {
    OrderStatus.OPEN: "O",
    OrderStatus.CONFIRMED: "C",
    OrderStatus.CLOSED: "X",
    OrderStatus.CANCELLED: "Z",
}


class MockErp(MockSystem):
    host = "erp"

    def __init__(self, world: World, secret: bytes, ledger: ErpLedger | None = None) -> None:
        super().__init__()
        self.world = world
        self._secret = secret
        self.ledger = ledger or ErpLedger()
        #: Bumped by anything that changes a line, including other users.
        self.line_versions: dict[tuple[str, str], int] = {}

    def amend_line(self, po_number: str, line_id: str, **changes: Any) -> None:
        """Another user edits the order while a run is in progress."""
        order = self.world.orders[po_number]
        lines = tuple(
            line.model_copy(update=changes) if line.line_id == line_id else line
            for line in order.lines
        )
        self.world.orders[po_number] = order.model_copy(update={"lines": lines})
        key = (po_number, line_id)
        self.line_versions[key] = self.line_versions.get(key, 1) + 1

    def _line(self, order: PurchaseOrder, line: OrderLine) -> dict[str, Any]:
        written = self.ledger.for_line(order.po_number, line.line_id)
        return {
            "lineNo": line.line_id,
            "materialNo": line.sku,
            "shortText": line.description,
            "orderQty": line.quantity,
            "unitPrice": float(line.unit_price * 100),
            "priceUnit": 1,
            "deliveryDate": line.promised_date.strftime("%Y%m%d"),
            "lineVersion": self.line_versions.get((order.po_number, line.line_id), 1),
            "confirmedQty": written["qty"] if written else None,
            "confirmedPrice": float(Decimal(written["price"]) * 100) if written else None,
            "confirmationNo": written["no"] if written else None,
            "plant": "0100",
            "storageLoc": "0001",
            "taxCode": "V1",
            "accountAssignment": "K",
            "glAccount": "400000",
        }

    def _order(self, order: PurchaseOrder) -> dict[str, Any]:
        return {
            "poNumber": order.po_number,
            "vendorNo": order.supplier_id,
            "docStatus": _STATUS[order.status],
            "currencyCode": order.currency,
            "docVersion": order.version,
            "contractNo": order.contract_ref,
            "lineItems": [self._line(order, line) for line in order.lines],
            "companyCode": "1000",
            "purchOrg": "1000",
            "purchGroup": "001",
            "docType": "NB",
            "incoterms": "DAP",
            "paymentTerms": "Z030",
            "createdBy": "buyer.desk@example.com",
            "createdOn": "20260401",
            "changedBy": "buyer.desk@example.com",
            "releaseState": "R",
            "headerText": "",
        }

    def route(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return reply(200, {"state": "UP"})
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme != "Assertion" or verify_assertion(self._secret, token) != "svc-foreman-agent":
            return reply(401, {"error": "assertion refused"})
        match (request.method, segments(request)):
            case ("GET", ["orders"]):
                return self._list_orders(request)
            case ("GET", ["structures"]):
                return reply(
                    200,
                    {
                        "items": [
                            {
                                "parentMaterial": b.assembly,
                                "componentMaterial": b.component,
                                "componentQty": b.quantity,
                            }
                            for b in self.world.bill
                        ]
                    },
                )
            case ("GET", ["production-orders"]):
                return reply(
                    200,
                    {
                        "items": [
                            {
                                "prodOrderNo": b.order_no,
                                "materialNo": b.assembly,
                                "basicStart": b.starts_on.strftime("%Y%m%d"),
                                "floatBeforeProduction": b.slack_days,
                                "plant": b.site,
                            }
                            for b in self.world.builds
                        ]
                    },
                )
            case ("GET", ["orders", po]) if po in self.world.orders:
                return reply(200, self._order(self.world.orders[po]))
            case ("GET", ["orders", po, "receipt"]) if po in self.world.receipts:
                receipt = self.world.receipts[po]
                return reply(
                    200,
                    {
                        "grNumber": receipt.receipt_id,
                        "poNumber": po,
                        "postedAt": receipt.received_at.isoformat(),
                        "items": [
                            {"lineNo": r.line_id, "grQty": r.received_quantity}
                            for r in receipt.lines
                        ],
                    },
                )
            case ("GET", ["orders", po, "invoice"]) if po in self.world.invoices:
                invoice = self.world.invoices[po]
                return reply(
                    200,
                    {
                        "invoiceNo": invoice.invoice_id,
                        "poNumber": po,
                        "currencyCode": invoice.currency,
                        "items": [
                            {
                                "lineNo": i.line_id,
                                "billedQty": i.quantity,
                                "unitPrice": float(i.unit_price * 100),
                            }
                            for i in invoice.lines
                        ],
                    },
                )
            case ("POST", ["orders", po, "lines", line, "confirm"]) if po in self.world.orders:
                return self._confirm(request, po, line)
            case _:
                return reply(404, {"error": "not found"})

    def _list_orders(self, request: httpx.Request) -> httpx.Response:
        numbers = sorted(self.world.orders)
        start = int(request.url.params.get("cursor", "0").removeprefix("c"))
        size = min(int(request.url.params.get("limit", "5")), 50)
        records = [self._order(self.world.orders[n]) for n in numbers[start : start + size]]
        more = start + size < len(numbers)
        return reply(200, {"records": records, "nextCursor": f"c{start + size}" if more else None})

    def _confirm(self, request: httpx.Request, po: str, line_id: str) -> httpx.Response:
        key = request.headers.get("idempotency-key")
        if not key:
            return reply(400, {"error": "Idempotency-Key is required"})
        body = loads(request.content)
        quantity, price = int(body["confirmedQty"]), Decimal(body["unitPrice"]) / 100
        earlier = self.ledger.entries.get(key)
        if earlier:
            same = (earlier["po"], earlier["line"], earlier["qty"], Decimal(earlier["price"]))
            if same != (po, line_id, quantity, price):
                return reply(422, {"error": "this Idempotency-Key belongs to another write"})
            return reply(200, {"confirmationNo": earlier["no"]}, {"idempotent-replay": "true"})
        order = self.world.orders[po]
        if order.line(line_id) is None:
            return reply(404, {"error": "no such line"})
        if order.status is not OrderStatus.OPEN:
            return reply(422, {"error": "the order is not open"})
        current = str(self.line_versions.get((po, line_id), 1))
        if self.ledger.for_line(po, line_id) or request.headers.get("if-match") != current:
            return reply(409, {"error": "the line changed", "lineVersion": current})
        entry = self.ledger.add(key, po, line_id, quantity, str(price))
        self.line_versions[(po, line_id)] = int(current) + 1
        return reply(201, {"confirmationNo": entry["no"]})
