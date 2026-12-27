"""Domain models refuse bad data, and state knows when to stop."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import BaseModel, ValidationError

from foreman.core.jsonsafe import canonical_dumps, dumps, loads
from foreman.core.types import Money
from foreman.models.agent_state import (
    AgentState,
    AgentStep,
    LineState,
    LineStatus,
    RunLimits,
    RunStatus,
    StopReason,
    ToolCall,
    action_signature,
)
from foreman.models.procurement import PurchaseOrder
from foreman.models.tenancy import Principal, Scope, Tenant
from tests.support import BUYER, confirmed_line, order_line

MONEY = st.decimals(min_value="0.01", max_value="1000000", places=2, allow_nan=False)


class _Priced(BaseModel):
    price: Money


def _order(**changes: Any) -> PurchaseOrder:
    values: dict[str, Any] = {
        "po_number": "PO-1",
        "supplier_id": "SUP-1",
        "currency": "GBP",
        "lines": (order_line("L1"), order_line("L2", quantity=5, unit_price=Decimal("0.10"))),
    }
    return PurchaseOrder(**(values | changes))


def _state(**changes: Any) -> AgentState:
    values: dict[str, Any] = {
        "run_id": "run_1",
        "po_number": "PO-1",
        "confirmation_id": "C-1",
        "principal": BUYER,
        "caller": BUYER,
        "started_at": datetime(2026, 5, 4, tzinfo=UTC),
    }
    return AgentState(**(values | changes))


def _call(name: str = "read", **arguments: Any) -> ToolCall:
    return ToolCall(call_id="c", name=name, arguments=arguments)


# --- Money ---------------------------------------------------------------------


@pytest.mark.parametrize("bad", [1.1, True, float("nan"), "abc", None])
def test_money_refuses_what_is_not_exact(bad: object) -> None:
    with pytest.raises(ValidationError):
        _Priced.model_validate({"price": bad})


@given(MONEY)
def test_money_survives_json_exactly(amount: Decimal) -> None:
    line = order_line(unit_price=amount)
    again = type(line).model_validate(loads(dumps(line.model_dump(mode="json"))))
    assert again.unit_price == amount
    assert isinstance(again.unit_price, Decimal)


def test_json_numbers_are_read_as_decimals() -> None:
    assert loads('{"price": 0.1}') == {"price": Decimal("0.1")}


def test_canonical_json_ignores_key_order() -> None:
    assert canonical_dumps({"b": 1, "a": 2}) == canonical_dumps({"a": 2, "b": 1})


# --- Procurement ---------------------------------------------------------------


@pytest.mark.parametrize(
    "change", [{"quantity": 0}, {"quantity": -5}, {"unit_price": Decimal(0)}, {"line_id": ""}]
)
def test_an_order_line_must_make_sense(change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        order_line(**change)


def test_a_supplier_may_confirm_nothing_but_not_less() -> None:
    assert confirmed_line(confirmed_quantity=0).line_value == 0
    with pytest.raises(ValidationError):
        confirmed_line(confirmed_quantity=-1)


@pytest.mark.parametrize("confidence", [-0.1, 1.1])
def test_confidence_is_a_probability(confidence: float) -> None:
    with pytest.raises(ValidationError):
        confirmed_line(extraction_confidence=confidence)


def test_order_total_is_worked_out_and_never_accepted() -> None:
    order = _order()
    assert order.total == Decimal("1000.50")
    raw = order.model_dump(mode="json") | {"total": "1.00"}
    assert PurchaseOrder.model_validate(raw).total == Decimal("1000.50")


def test_order_rejects_repeated_lines_empty_orders_and_unknown_fields() -> None:
    with pytest.raises(ValidationError, match="unique"):
        _order(lines=(order_line("L1"), order_line("L1")))
    with pytest.raises(ValidationError):
        _order(lines=())
    with pytest.raises(ValidationError):
        _order(approved=True)


def test_order_finds_its_lines() -> None:
    order = _order()
    assert order.line("L2") is order.lines[1]
    assert order.line("L9") is None


def test_domain_objects_cannot_be_changed() -> None:
    with pytest.raises(ValidationError):
        order_line().quantity = 1


@pytest.mark.parametrize("tenant_id", ["", "Upper", "a/b", "../x", "-lead", "x" * 64])
def test_tenant_ids_are_safe_to_use_in_a_name(tenant_id: str) -> None:
    with pytest.raises(ValidationError):
        Tenant(tenant_id=tenant_id, name="n")
    with pytest.raises(ValidationError):
        Principal(principal_id="p", tenant_id=tenant_id, role="buyer")


def test_scopes_know_whether_they_write() -> None:
    assert {s for s in Scope if s.is_write} == {Scope.WRITE_ORDERS, Scope.WRITE_ESCALATIONS}


# --- State ---------------------------------------------------------------------


def test_state_round_trips_through_json() -> None:
    state = _state(purchase_order=_order(), line_states={"L1": LineState(line_id="L1")})
    assert AgentState.model_validate(loads(dumps(state.model_dump(mode="json")))) == state


def test_action_signature_ignores_order_and_spacing() -> None:
    assert action_signature(_call(a="x  y", b=1)) == action_signature(_call(b=1, a="x y"))
    assert action_signature(_call(a=1)) != action_signature(_call(a=2))
    assert action_signature(_call("one", a=1)) != action_signature(_call("two", a=1))


@pytest.mark.parametrize(
    "pattern", ["AA", "ABAB", "ABCABC", "ABA"], ids=["repeat", "oscillation", "three", "return"]
)
def test_cycles_of_any_length_are_seen(pattern: str) -> None:
    state = _state()
    assert any(state.note_actions([_call(letter)]) for letter in pattern)


def test_different_actions_are_not_a_cycle() -> None:
    state = _state()
    assert not any(state.note_actions([_call(po=str(n))]) for n in range(20))


def test_progress_makes_a_repeat_legitimate() -> None:
    state = _state()
    state.note_actions([_call("A")])
    state.note_progress()
    assert not state.note_actions([_call("A")])


def test_the_cycle_window_is_bounded() -> None:
    state = _state(limits=RunLimits(cycle_window=2))
    for name in "ABC":
        state.note_actions([_call(name)])
    assert len(state.recent_actions) == 2


def test_limits_are_reported_by_name() -> None:
    limits = RunLimits(max_steps=2, max_tokens=100)
    assert _state(limits=limits).is_over_limits() is None
    steps = [AgentStep(index=i, name="x") for i in range(2)]
    assert _state(limits=limits, steps=steps).is_over_limits() is StopReason.MAX_STEPS
    assert _state(limits=limits, tokens_used=100).is_over_limits() is StopReason.MAX_TOKENS


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        ([LineStatus.CONFIRMED, LineStatus.PARTIALLY_CONFIRMED], RunStatus.COMPLETED),
        ([LineStatus.CONFIRMED, LineStatus.ESCALATED, LineStatus.BLOCKED], RunStatus.ESCALATED),
        ([LineStatus.CONFIRMED, LineStatus.BLOCKED], RunStatus.BLOCKED),
        ([LineStatus.REJECTED], RunStatus.COMPLETED),
        ([], RunStatus.FAILED),
    ],
)
def test_a_run_amounts_to_what_its_lines_say(lines: list[LineStatus], expected: RunStatus) -> None:
    states = {str(i): LineState(line_id=str(i), status=s) for i, s in enumerate(lines)}
    assert _state(line_states=states).settled_status() is expected
    assert _state(line_states=states).all_lines_terminal is bool(lines)
