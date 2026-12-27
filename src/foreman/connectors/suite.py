"""The four systems together, and a complete set of mock ones."""

from __future__ import annotations

import random
import secrets
from collections.abc import Callable
from dataclasses import dataclass

from pydantic import SecretStr

from foreman.connectors.auth import (
    ApiKeyAuth,
    ClientCredentialsAuth,
    RefreshingAuth,
    ServiceAccountAuth,
)
from foreman.connectors.base import HttpConnector
from foreman.connectors.crm import CrmConnector
from foreman.connectors.erp import ErpConnector
from foreman.connectors.logistics import LogisticsConnector
from foreman.connectors.mocks.crm import MockCrm
from foreman.connectors.mocks.erp import ErpLedger, MockErp
from foreman.connectors.mocks.logistics import MockLogistics
from foreman.connectors.mocks.portal import MockPortal
from foreman.connectors.mocks.world import World
from foreman.connectors.portal import PortalConnector
from foreman.models.procurement import BillLine, ProductionOrder, PurchaseOrder, Shipment
from foreman.obs.tracing import Tracer
from foreman.utils.clock import Clock, SystemClock
from foreman.utils.ratelimit import AdaptiveLimiter
from foreman.utils.retry import BreakerState

__all__ = ["MockSystems", "Systems", "connect_mocks"]


@dataclass(frozen=True)
class Systems:
    erp: ErpConnector
    crm: CrmConnector
    portal: PortalConnector
    logistics: LogisticsConnector

    def all(self) -> tuple[HttpConnector, ...]:
        return (self.erp, self.crm, self.portal, self.logistics)

    # What the graph is built from. Structure lives in the ERP and movement in logistics.

    async def purchase_orders(self) -> list[PurchaseOrder]:
        return [order async for order in self.erp.orders()]

    async def shipments_for(self, po_number: str) -> tuple[Shipment, ...]:
        return await self.logistics.shipments(po_number)

    async def bill_of_materials(self) -> tuple[BillLine, ...]:
        return await self.erp.bill_of_materials()

    async def production_orders(self) -> tuple[ProductionOrder, ...]:
        return await self.erp.production_orders()

    def on_breaker_change(
        self, *, withdraw: Callable[[str], None], restore: Callable[[str], None]
    ) -> None:
        """Take a system's tools away while its breaker is open, and give them back after.

        Half-open gives them back too: the probe that closes the breaker is a real call,
        and nothing can make one while the tools are gone.
        """

        def moved(name: str, state: BreakerState) -> None:
            (withdraw if state is BreakerState.OPEN else restore)(name)

        for connector in self.all():
            connector.breaker.subscribe(moved)


@dataclass(frozen=True)
class MockSystems:
    """The servers behind the connectors, for a test to break or inspect."""

    world: World
    erp: MockErp
    crm: MockCrm
    portal: MockPortal
    logistics: MockLogistics

    @property
    def ledger(self) -> ErpLedger:
        return self.erp.ledger


def connect_mocks(
    world: World,
    *,
    clock: Clock | None = None,
    tracer: Tracer | None = None,
    ledger: ErpLedger | None = None,
    seed: int = 0,
    portal_requests_per_minute: int = 600,
) -> tuple[Systems, MockSystems]:
    """Start four mock systems and connect to each with its own kind of credential.

    The credentials are made up here, used here, and never leave the process.
    """
    clock = clock or SystemClock()
    service_secret, client_secret = secrets.token_bytes(32).hex(), secrets.token_urlsafe(24)
    api_key, refresh_token = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    mocks = MockSystems(
        world=world,
        erp=MockErp(world, service_secret.encode(), ledger),
        crm=MockCrm(world, client_secret, clock.monotonic),
        portal=MockPortal(
            world, {api_key}, clock.monotonic, requests_per_minute=portal_requests_per_minute
        ),
        logistics=MockLogistics(world, refresh_token, clock.monotonic),
    )
    rng = random.Random(seed)
    crm_http, logistics_http = mocks.crm.client(), mocks.logistics.client()
    systems = Systems(
        erp=ErpConnector(
            mocks.erp.client(),
            ServiceAccountAuth("svc-foreman-agent", SecretStr(service_secret), clock),
            clock=clock,
            tracer=tracer,
            rng=rng,
        ),
        crm=CrmConnector(
            crm_http,
            ClientCredentialsAuth(
                crm_http,
                token_path="/token",
                client_id="foreman",
                client_secret=SecretStr(client_secret),
                scopes=frozenset({"suppliers:read", "contracts:read"}),
                clock=clock,
            ),
            clock=clock,
            tracer=tracer,
            rng=rng,
        ),
        portal=PortalConnector(
            mocks.portal.client(),
            ApiKeyAuth(SecretStr(api_key)),
            clock=clock,
            tracer=tracer,
            rng=rng,
            limiter=AdaptiveLimiter(portal_requests_per_minute / 60, burst=20, clock=clock),
        ),
        logistics=LogisticsConnector(
            logistics_http,
            RefreshingAuth(
                logistics_http,
                refresh_path="/oauth/refresh",
                refresh_token=SecretStr(refresh_token),
                clock=clock,
            ),
            clock=clock,
            tracer=tracer,
            rng=rng,
        ),
    )
    return systems, mocks
