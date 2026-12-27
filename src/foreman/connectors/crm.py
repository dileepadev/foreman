"""CRM: suppliers and contract references. OAuth client credentials, soft deletes."""

from __future__ import annotations

from collections.abc import AsyncIterator

from pydantic import BaseModel

from foreman.connectors.base import HttpConnector, MutationResult, path
from foreman.core.errors import PermanentError
from foreman.models.procurement import Supplier, SupplierStatus

__all__ = ["CrmConnector"]


class CrmConnector(HttpConnector):
    name = "crm"

    async def get(self, resource: str, /, **params: str) -> BaseModel:
        if resource != "supplier":
            raise PermanentError(f"crm has no resource {resource!r}")
        return await self.supplier(params["supplier_id"])

    def list(self, resource: str, /, **params: str) -> AsyncIterator[BaseModel]:
        raise PermanentError(f"crm cannot list {resource!r}")

    async def supplier(self, supplier_id: str) -> Supplier:
        """The supplier, without contact details: no decision needs them."""
        body = await self._read(path("suppliers", supplier_id))
        # Deleted rows still come back, marked. Reading one as live would revive a contract.
        live = [c["contract_ref"] for c in body["contracts"] if not c["is_deleted"]]
        active = body["lifecycle_stage"] == "active" and not body["is_deleted"]
        return Supplier(
            supplier_id=body["supplier_id"],
            name=body["legal_name"],
            status=SupplierStatus.ACTIVE if active else SupplierStatus.INACTIVE,
            contract_ref=live[0] if live else None,
        )

    async def knows_contact(self, supplier_id: str, name: str) -> bool:
        """Whether this person is on file. The answer leaves here; their details do not."""
        contact = (await self._read(path("suppliers", supplier_id))).get("primary_contact")
        known = str(contact["full_name"]) if contact else ""
        return bool(known) and known.casefold().split() == name.casefold().split()

    async def mutate(
        self, resource: str, payload: BaseModel, *, idempotency_key: str
    ) -> MutationResult:
        raise PermanentError("the crm connector is read-only")
