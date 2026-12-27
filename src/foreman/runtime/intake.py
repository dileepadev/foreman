"""What starts a run: a supplier's document, and the prices to check it against."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Protocol

from pydantic import BaseModel, ConfigDict

from foreman.connectors.portal import PortalConnector
from foreman.core.errors import ForemanError, PermanentError

__all__ = ["IncomingDocument", "Intake", "PortalIntake"]


class IncomingDocument(BaseModel):
    """A document from outside. ``text`` is untrusted and is never stored with the run."""

    model_config = ConfigDict(frozen=True)

    confirmation_id: str
    po_number: str
    supplier_id: str
    currency: str
    received_at: datetime
    source_uri: str
    text: str


class Intake(Protocol):
    async def document(self, confirmation_id: str) -> IncomingDocument: ...

    async def list_price(self, supplier_id: str, sku: str, currency: str) -> Decimal | None:
        """The portal's price for a part, or ``None`` when it lists none in this currency."""
        ...


class PortalIntake:
    def __init__(self, portal: PortalConnector) -> None:
        self._portal = portal

    async def document(self, confirmation_id: str) -> IncomingDocument:
        found = await self._portal.confirmation(confirmation_id)
        if found.media_type != "text/plain":
            raise PermanentError(f"cannot read {found.media_type} here; ingest it first")
        return IncomingDocument(
            confirmation_id=found.confirmation_id,
            po_number=found.po_number,
            supplier_id=found.supplier_id,
            currency=found.currency,
            received_at=found.received_at,
            source_uri=f"portal://confirmations/{found.confirmation_id}",
            text=found.body,
        )

    async def list_price(self, supplier_id: str, sku: str, currency: str) -> Decimal | None:
        try:
            listed = await self._portal.list_price(supplier_id, sku)
        except PermanentError:
            return None
        except ForemanError:
            raise
        return listed.unit_price if listed.currency == currency else None
