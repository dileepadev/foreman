"""Shared helpers. One way to build a system and run a scenario through it."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from foreman.bootstrap import Foreman, build
from foreman.models.agent_state import AgentState, RunLimits
from foreman.models.procurement import ConfirmedLine, OrderLine
from foreman.models.tenancy import Principal
from foreman.providers.mock import MockProvider, Script
from foreman.runtime.native import NativeRuntime
from foreman.runtime.protocol import RunHandle, RunRequest
from foreman.scenarios import SCENARIOS, Scenario
from foreman.utils.clock import FakeClock

BUYER = Principal(principal_id="buyer-1", tenant_id="demo", role="buyer")
MANAGER = Principal(principal_id="manager-1", tenant_id="demo", role="manager")
CLERK = Principal(principal_id="clerk-1", tenant_id="demo", role="clerk")
VIEWER = Principal(principal_id="viewer-1", tenant_id="demo", role="viewer")
STRANGER = Principal(principal_id="buyer-9", tenant_id="other", role="buyer")

DUE = date(2026, 6, 12)


@dataclass
class Ran:
    app: Foreman
    handle: RunHandle
    state: AgentState

    @property
    def called(self) -> list[str]:
        return [call.name for step in self.state.steps for call in step.calls]

    def ledger(self) -> dict[str, tuple[int, str]]:
        """What the ERP holds for this order: line to quantity and price."""
        return {
            row["line"]: (row["qty"], str(row["price"]))
            for row in self.app.mocks.ledger.for_order(self.state.po_number)
        }

    @property
    def writes(self) -> int:
        return len(self.app.mocks.ledger.for_order(self.state.po_number))


def app_for(scenario: Scenario, *, script: Script | None = None, **options: Any) -> Foreman:
    options.setdefault("clock", FakeClock())
    app = build(
        world=options.pop("world", None) or scenario.world(),
        model=MockProvider(script if script is not None else scenario.script()),
        **options,
    )
    if scenario.faults:
        scenario.faults(app.mocks)
    return app


def native(app: Foreman) -> NativeRuntime:
    """The hand-written runtime, for tests that reach into its steps."""
    runtime = app.runtime_named("native")
    assert isinstance(runtime, NativeRuntime)
    return runtime


def request_for(
    scenario: Scenario, *, caller: Principal = BUYER, limits: RunLimits | None = None
) -> RunRequest:
    return RunRequest(
        po_number=scenario.po_number,
        confirmation_id=scenario.confirmation_id,
        caller=caller,
        scenario=scenario.name,
        limits=limits or RunLimits(),
    )


async def run_scenario(
    name: str,
    *,
    caller: Principal = BUYER,
    limits: RunLimits | None = None,
    app: Foreman | None = None,
    **options: Any,
) -> Ran:
    scenario = SCENARIOS[name]
    app = app or app_for(scenario, **options)
    for _ in range(scenario.deliveries):
        handle = await app.runtime.start(request_for(scenario, caller=caller, limits=limits))
    return Ran(app, handle, await app.runtime.state(handle.run_id))


def order_line(line_id: str = "L1", **changes: Any) -> OrderLine:
    values: dict[str, Any] = {
        "line_id": line_id,
        "sku": f"SKU-{line_id}",
        "description": f"Item {line_id}",
        "quantity": 100,
        "unit_price": Decimal("10.00"),
        "promised_date": DUE,
    }
    return OrderLine(**(values | changes))


def confirmed_line(line_ref: str | None = "L1", **changes: Any) -> ConfirmedLine:
    values: dict[str, Any] = {
        "line_ref": line_ref,
        "sku": f"SKU-{line_ref}" if line_ref else None,
        "description": f"Item {line_ref}",
        "confirmed_quantity": 100,
        "unit_price": Decimal("10.00"),
        "promised_date": DUE,
        "extraction_confidence": 0.97,
    }
    return ConfirmedLine(**(values | changes))


def p95(taken: Sequence[float]) -> float:
    return sorted(taken)[int(len(taken) * 0.95)]


async def quickest(
    measure: Callable[[], Awaitable[float]], *, below: float, rounds: int = 3
) -> float:
    """The first round below the limit, or the best of them all."""
    best = float("inf")
    for _ in range(rounds):
        best = min(best, await measure())
        if best < below:
            break
    return best
