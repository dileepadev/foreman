"""Mock CRM: snake_case, short-lived OAuth tokens, and deleted rows that still come back."""

from __future__ import annotations

import secrets
from collections.abc import Callable
from urllib.parse import parse_qs

import httpx

from foreman.connectors.mocks.base import MockSystem, reply, segments
from foreman.connectors.mocks.world import World
from foreman.models.procurement import SupplierStatus

__all__ = ["MockCrm"]


class MockCrm(MockSystem):
    host = "crm"

    def __init__(
        self,
        world: World,
        client_secret: str,
        monotonic: Callable[[], float],
        *,
        token_seconds: int = 300,
    ) -> None:
        super().__init__()
        self.world = world
        self._client_secret = client_secret
        self._monotonic = monotonic
        self._token_seconds = token_seconds
        self._tokens: dict[str, tuple[float, frozenset[str]]] = {}

    def revoke_all(self) -> None:
        self._tokens.clear()

    def _token(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if form.get("grant_type") != "client_credentials" or not secrets.compare_digest(
            form.get("client_secret", ""), self._client_secret
        ):
            return reply(400, {"error": "invalid_client"})
        allowed = {"suppliers:read", "contracts:read"}
        granted = frozenset(form.get("scope", "").split()) & allowed
        token = secrets.token_urlsafe(24)
        self._tokens[token] = (self._monotonic() + self._token_seconds, granted)
        return reply(
            200,
            {
                "access_token": token,
                "expires_in": self._token_seconds,
                "scope": " ".join(sorted(granted)),
            },
        )

    def route(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return reply(200, {"ok": True})
        if (request.method, request.url.path) == ("POST", "/token"):
            return self._token(request)
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        expiry, scopes = self._tokens.get(token, (0.0, frozenset[str]()))
        if self._monotonic() >= expiry:
            return reply(401, {"error": "invalid_token"})
        if "suppliers:read" not in scopes:
            return reply(403, {"error": "insufficient_scope"})
        match segments(request):
            case ["suppliers", supplier_id] if supplier_id in self.world.suppliers:
                return reply(200, self._supplier(supplier_id))
            case _:
                return reply(404, {"error": "not_found"})

    def _supplier(self, supplier_id: str) -> dict[str, object]:
        supplier = self.world.suppliers[supplier_id]
        contact = self.world.contacts.get(supplier_id)
        contracts = []
        if supplier.contract_ref:
            contracts.append(
                {
                    "contract_ref": supplier.contract_ref,
                    "is_deleted": supplier.contract_ref in self.world.deleted_contracts,
                }
            )
        contracts.append({"contract_ref": f"{supplier_id}-EXPIRED", "is_deleted": True})
        return {
            "supplier_id": supplier_id,
            "legal_name": supplier.name,
            "lifecycle_stage": "active"
            if supplier.status is SupplierStatus.ACTIVE
            else "offboarded",
            "is_deleted": False,
            "account_tier": "B",
            "region_code": "EMEA",
            "primary_contact": {
                "full_name": contact.name,
                "email": contact.email,
                "phone": contact.phone,
            }
            if contact
            else None,
            "contracts": contracts,
        }
