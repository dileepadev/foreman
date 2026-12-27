"""The four systems, broken on purpose in every way the documents claim to survive."""

from __future__ import annotations

import asyncio
import json
import random
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import SecretStr

from foreman.connectors.auth import ApiKeyAuth
from foreman.connectors.erp import LineConfirmation
from foreman.connectors.logistics import ShipmentInbox
from foreman.connectors.mocks.base import Fault
from foreman.connectors.mocks.world import World
from foreman.connectors.resolver import (
    resolve_contract_ref,
    resolve_promised_date,
    resolve_received_quantity,
    resolve_supplier_status,
    resolve_unit_price,
)
from foreman.connectors.suite import MockSystems, Systems, connect_mocks
from foreman.core.errors import (
    AuthExpired,
    CircuitOpen,
    ConflictError,
    PermanentError,
    TransientError,
)
from foreman.models.procurement import GoodsReceipt, ReceiptLine, Shipment
from foreman.obs.tracing import MemorySink, SpanKind, Tracer
from foreman.scenarios import all_worlds
from foreman.utils.clock import FakeClock
from foreman.utils.signing import sign_webhook

Pair = tuple[Systems, MockSystems, FakeClock]


@pytest.fixture
def pair() -> Pair:
    return connected()


def connected(world: World | None = None, **options: Any) -> Pair:
    clock = FakeClock()
    systems, mocks = connect_mocks(world or all_worlds(), clock=clock, **options)
    return systems, mocks, clock


def write(line: str = "L1", **changes: Any) -> LineConfirmation:
    values: dict[str, Any] = {
        "po_number": "PO-1001",
        "line_id": line,
        "quantity": 100,
        "unit_price": Decimal("12.50"),
        "line_version": 1,
    }
    return LineConfirmation(**(values | changes))


# --- One model from four dialects --------------------------------------------------


async def test_each_dialect_becomes_the_same_domain_types(pair: Pair) -> None:
    systems, mocks, _ = pair
    order = await systems.erp.order("PO-1001")
    # The ERP says pence as a float and dates as digits. Neither gets past the edge.
    assert order == mocks.world.orders["PO-1001"]
    assert isinstance(order.lines[0].unit_price, Decimal)
    listed = await systems.portal.list_price(order.supplier_id, order.lines[0].sku)
    assert listed.unit_price == order.lines[0].unit_price
    supplier = await systems.crm.supplier(order.supplier_id)
    assert supplier.supplier_id == order.supplier_id


async def test_nobody_elses_fields_come_through(pair: Pair) -> None:
    systems, _, _ = pair
    order = (await systems.erp.order("PO-1001")).model_dump_json()
    supplier = (await systems.crm.supplier("SUP-1001")).model_dump_json()
    for leaked in ("glAccount", "createdBy", "buyer.desk", "email", "phone"):
        assert leaked not in order + supplier


# --- Faults --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "faults",
    [
        [Fault("timeout")],
        [Fault("status", status=503, times=3)],
        [Fault("status", status=500), Fault("timeout"), Fault("status", status=502)],
    ],
    ids=["timeout", "burst of 503", "mixed"],
)
async def test_a_passing_fault_is_survived(pair: Pair, faults: list[Fault]) -> None:
    systems, mocks, _ = pair
    # Copied, because a fault counts itself down.
    mocks.erp.faults = [Fault(**vars(f)) for f in faults]
    assert (await systems.erp.order("PO-1001")).po_number == "PO-1001"


async def test_the_portal_says_when_to_come_back_and_is_obeyed(pair: Pair) -> None:
    systems, mocks, clock = pair
    mocks.portal.faults = [Fault("status", status=429, retry_after="7")]
    before = clock.monotonic()
    await systems.portal.confirmation("C-1001")
    assert clock.monotonic() - before >= 7


@pytest.mark.parametrize("status", [400, 403, 404, 422])
async def test_an_answer_that_will_not_change_is_not_asked_for_again(
    pair: Pair, status: int
) -> None:
    systems, mocks, _ = pair
    mocks.erp.faults = [Fault("status", status=status, times=9)]
    with pytest.raises(PermanentError):
        await systems.erp.order("PO-1001")
    assert mocks.erp.count("GET") == 1


async def test_half_an_answer_is_not_an_answer(pair: Pair) -> None:
    systems, mocks, _ = pair
    mocks.erp.faults = [Fault("malformed", times=9)]
    with pytest.raises((PermanentError, TransientError)):
        await systems.erp.order("PO-1001")


async def test_an_error_does_not_repeat_what_the_system_said(pair: Pair) -> None:
    systems, mocks, _ = pair
    mocks.erp.faults = [Fault("status", status=400)]
    with pytest.raises(PermanentError) as caught:
        await systems.erp.order("PO-1001")
    assert "injected fault" not in str(caught.value)


async def test_a_dead_system_is_left_alone_and_then_tried_once(pair: Pair) -> None:
    systems, mocks, clock = pair
    gone: set[str] = set()
    systems.on_breaker_change(withdraw=gone.add, restore=gone.discard)
    mocks.erp.faults = [Fault("status", status=503, times=99)]
    for _ in range(2):
        with pytest.raises(TransientError):
            await systems.erp.order("PO-1001")
    assert gone == {"erp"}
    asked = mocks.erp.count("GET")
    with pytest.raises(CircuitOpen):
        await systems.erp.order("PO-1001")
    assert mocks.erp.count("GET") == asked
    mocks.erp.faults.clear()
    clock.advance(31)
    assert await systems.erp.order("PO-1001")
    assert gone == set()


async def test_every_call_leaves_a_span_that_says_how_hard_it_was() -> None:
    clock, sink = FakeClock(), MemorySink()
    tracer = Tracer([sink], clock=clock)
    systems, mocks = connect_mocks(all_worlds(), clock=clock, tracer=tracer)
    mocks.erp.faults = [Fault("status", status=503, times=2)]
    with tracer.run("run-1", "demo", "test"):
        await systems.erp.order("PO-1001")
    (span,) = [s for s in sink.spans if s.kind is SpanKind.CONNECTOR]
    assert span.attributes["retries"] == 2
    assert span.attributes["connector"] == "erp"


# --- Writes --------------------------------------------------------------------------


async def test_a_write_whose_answer_was_lost_happens_once(pair: Pair) -> None:
    systems, mocks, _ = pair
    mocks.erp.faults = [Fault("drop_response", path_contains="confirm")]
    result = await systems.erp.mutate("line_confirmation", write(), idempotency_key="k" * 20)
    assert result.replayed
    assert len(mocks.ledger.for_order("PO-1001")) == 1


async def test_a_key_stands_for_one_write_at_the_erp_too(pair: Pair) -> None:
    systems, mocks, _ = pair
    await systems.erp.mutate("line_confirmation", write(), idempotency_key="k" * 20)
    for other in (write("L2", quantity=40), write(quantity=99), write(unit_price="12.51")):
        with pytest.raises(PermanentError):
            await systems.erp.mutate("line_confirmation", other, idempotency_key="k" * 20)
    assert len(mocks.ledger.for_order("PO-1001")) == 1


async def test_a_line_that_moved_is_not_overwritten(pair: Pair) -> None:
    systems, mocks, _ = pair
    mocks.erp.amend_line("PO-1001", "L1", quantity=80)
    with pytest.raises(ConflictError):
        await systems.erp.mutate("line_confirmation", write(), idempotency_key="k" * 20)
    assert not mocks.ledger.for_order("PO-1001")


async def test_the_portal_accepts_before_it_shows(pair: Pair) -> None:
    systems, _, _ = pair
    await systems.portal.acknowledge("C-1001", idempotency_key="k" * 20)
    assert (await systems.portal.confirmation("C-1001", fresh=True)).state == "RECEIVED"
    assert await systems.portal.wait_until("C-1001", "ACKNOWLEDGED")


async def test_a_read_only_system_refuses_a_write(pair: Pair) -> None:
    systems, _, _ = pair
    for connector in (systems.crm, systems.logistics):
        with pytest.raises(PermanentError, match="read-only"):
            await connector.mutate("anything", write(), idempotency_key="k" * 20)


# --- Credentials -----------------------------------------------------------------------


@pytest.mark.parametrize("name", ["crm", "logistics"])
async def test_twenty_callers_with_no_token_fetch_one(pair: Pair, name: str) -> None:
    systems, mocks, clock = pair

    async def read() -> Any:
        if name == "crm":
            return await systems.crm.supplier("SUP-1001")
        return await systems.logistics.shipments("PO-1001")

    def fetched() -> int:
        return mocks.crm.count("POST", "/token") if name == "crm" else mocks.logistics.refreshes

    await asyncio.gather(*(read() for _ in range(20)))
    assert fetched() == 1
    clock.advance(4000)
    await asyncio.gather(*(read() for _ in range(20)))
    assert fetched() == 2


@pytest.mark.parametrize("name", ["crm", "logistics"])
async def test_a_token_revoked_early_is_replaced_once(pair: Pair, name: str) -> None:
    systems, mocks, _ = pair
    await systems.crm.supplier("SUP-1001")
    await systems.logistics.shipments("PO-1001")
    mocks.crm.revoke_all()
    mocks.logistics.expire_all()
    if name == "crm":
        assert await systems.crm.supplier("SUP-1002")
    else:
        await systems.logistics.shipments("PO-1002")


async def test_a_credential_that_stays_refused_stops_the_call(pair: Pair) -> None:
    systems, mocks, _ = pair
    mocks.erp.faults = [Fault("status", status=401, times=99)]
    with pytest.raises((AuthExpired, PermanentError)):
        await systems.erp.order("PO-1001")
    assert mocks.erp.count("GET") == 2


async def test_a_key_can_be_rotated_without_a_gap(pair: Pair) -> None:
    systems, mocks, _ = pair
    auth = systems.portal.auth
    assert isinstance(auth, ApiKeyAuth)
    (old,) = mocks.portal.keys
    systems.portal.auth = ApiKeyAuth(SecretStr("the-new-key"), SecretStr(old))
    # The portal has not heard of the new key yet, and then it has forgotten the old one.
    assert await systems.portal.confirmation("C-1001")
    mocks.portal.keys = {"the-new-key"}
    systems.portal.auth = ApiKeyAuth(SecretStr("the-new-key"), SecretStr(old))
    assert await systems.portal.confirmation("C-1002")


def test_credentials_do_not_print() -> None:
    auth = ApiKeyAuth(SecretStr("a-very-secret-key"))
    assert "a-very-secret-key" not in repr(auth) + str(vars(auth))


# --- Pages -------------------------------------------------------------------------------


async def test_every_order_arrives_once_across_pages(pair: Pair) -> None:
    systems, mocks, _ = pair
    seen = [o.po_number async for o in systems.erp.orders()]
    assert seen == sorted(mocks.world.orders)
    assert mocks.erp.count("GET", "/orders") > 1


# --- Delivery events ----------------------------------------------------------------------

SECRET = b"a shared secret"
START = datetime(2026, 6, 1, 8, 0, tzinfo=UTC)


def event(number: int, kind: str, hours: int) -> bytes:
    at = START + timedelta(hours=hours)
    return json.dumps(
        {
            "event_id": f"evt-{number}",
            "shipment_id": "SH-1",
            "kind": f"shipment.{kind}",
            "occurred_at": at.isoformat(),
        }
    ).encode()


@given(st.randoms(use_true_random=False), st.integers(1, 4))
def test_events_in_any_order_and_any_number_end_the_same(rng: random.Random, copies: int) -> None:
    clock = FakeClock()
    inbox = ShipmentInbox(SECRET, clock)
    events = [event(1, "dispatched", 1), event(2, "delayed", 5), event(3, "delivered", 9)] * copies
    rng.shuffle(events)
    fresh = sum(inbox.receive(e, sign_webhook(SECRET, e, clock.now())) for e in events)
    assert fresh == 3
    assert inbox.status("SH-1") == "delivered"


def test_an_unsigned_event_is_refused_before_it_is_read() -> None:
    clock = FakeClock()
    inbox = ShipmentInbox(SECRET, clock)
    body = b"not even json"
    for header in ("", "t=1,v1=00", sign_webhook(b"another secret", body, clock.now())):
        with pytest.raises(PermanentError, match="signature"):
            inbox.receive(body, header)
    assert inbox.status("SH-1") is None


# --- Who is right ---------------------------------------------------------------------------

TEN, ELEVEN = Decimal("10.00"), Decimal("11.00")


def shipment(arrives: date, departed: bool = True, delivered: int | None = None) -> Shipment:
    return Shipment(
        shipment_id="SH-1",
        po_number="PO-1",
        sku="A",
        departed=departed,
        estimated_arrival=arrives,
        delivered_quantity=delivered,
    )


def test_the_erps_price_stands_and_the_portals_is_reported() -> None:
    agreed = resolve_unit_price("PO-1/L1", TEN, TEN)
    assert (agreed.value, agreed.conflicts) == (TEN, ())
    disputed = resolve_unit_price("PO-1/L1", TEN, ELEVEN)
    assert disputed.value == TEN
    (conflict,) = disputed.conflicts
    assert (conflict.authority, conflict.other) == ("erp", "portal")
    assert (conflict.authority_value, conflict.other_value) == ("10.00", "11.00")
    assert disputed.confidence < agreed.confidence


def test_goods_on_the_move_overrule_a_promise() -> None:
    promised, later = date(2026, 6, 1), date(2026, 6, 9)
    assert resolve_promised_date("x", promised, [shipment(later)]).value == later
    assert resolve_promised_date("x", promised, [shipment(later)]).conflicts
    # Not left yet, so the estimate is worth no more than the promise.
    assert resolve_promised_date("x", promised, [shipment(later, departed=False)]).value == promised
    assert resolve_promised_date("x", later, [shipment(promised)]).value == later
    assert resolve_promised_date("x", None, [shipment(later)]).value == later


async def test_an_order_cannot_revive_a_dead_contract(pair: Pair) -> None:
    systems, _, _ = pair
    order = await systems.erp.order("PO-1001")
    supplier = await systems.crm.supplier(order.supplier_id)
    withdrawn = supplier.model_copy(update={"contract_ref": None})
    quoted = order.model_copy(update={"contract_ref": "CT-OLD"})
    resolved = resolve_contract_ref(withdrawn, quoted)
    assert resolved.value is None
    assert resolved.conflicts[0].other_value == "CT-OLD"
    assert resolve_supplier_status(supplier).source == "crm"


def test_a_short_delivery_shows_against_the_carriers_word() -> None:
    receipt = GoodsReceipt(
        receipt_id="GR-1",
        po_number="PO-1",
        lines=(ReceiptLine(line_id="L1", received_quantity=90),),
        received_at=START,
    )
    arrived = [shipment(date(2026, 6, 1), delivered=100)]
    disputed = resolve_received_quantity("PO-1/L1", receipt, arrived, "L1")
    assert (disputed.value, len(disputed.conflicts)) == (90, 1)
    assert not resolve_received_quantity("PO-1/L1", None, arrived, "L1").conflicts


async def test_health_reports_each_system(pair: Pair) -> None:
    systems, mocks, _ = pair
    mocks.crm.faults = [Fault("status", status=503, times=99)]
    health = {h.connector: h.healthy for h in [await c.health() for c in systems.all()]}
    assert health == {"erp": True, "crm": False, "portal": True, "logistics": True}
