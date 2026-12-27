"""What has been run, and picking up what was dropped."""

from __future__ import annotations

import asyncio
import base64
import binascii
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Query
from pydantic import BaseModel

from foreman.api.context import Caller, ServiceDep, need
from foreman.api.limits import Refused
from foreman.core.errors import PermanentError
from foreman.core.types import Money
from foreman.models.agent_state import AgentState, RunStatus, StopReason
from foreman.models.tenancy import Scope
from foreman.runtime.store import RunSummary

__all__ = ["router"]

router = APIRouter(prefix="/runs", tags=["history"])


class LineView(BaseModel):
    line_id: str
    sku: str
    status: str
    #: The rule that decided it, with the figure it saw.
    rule: str | None
    explanation: str
    confirmed_quantity: int | None
    confirmed_price: Money | None
    review_id: str | None
    confirmation_no: str | None


class RunView(BaseModel):
    run_id: str
    po_number: str
    confirmation_id: str
    status: RunStatus
    stop_reason: StopReason | None
    detail: str
    started_at: datetime
    steps: int
    tokens: int
    cost_cents: Money
    policy_version: int | None
    lines: list[LineView]
    suspected_injection: list[str]
    degraded: list[str]


class RunPage(BaseModel):
    runs: list[RunSummary]
    next_cursor: str | None = None


def view(state: AgentState) -> RunView:
    return RunView(
        run_id=state.run_id,
        po_number=state.po_number,
        confirmation_id=state.confirmation_id,
        status=state.status,
        stop_reason=state.stop_reason,
        detail=state.stop_detail,
        started_at=state.started_at,
        steps=len(state.steps),
        tokens=state.tokens_used,
        cost_cents=state.cost_cents,
        policy_version=state.policy_version,
        lines=[
            LineView(
                line_id=line.line_id,
                sku=line.sku,
                status=line.status,
                rule=line.primary_rule.label if line.primary_rule else None,
                explanation=line.explanation,
                confirmed_quantity=line.confirmed_quantity,
                confirmed_price=line.confirmed_price,
                review_id=line.review_id,
                confirmation_no=line.confirmation_no,
            )
            for line in state.line_states.values()
        ],
        suspected_injection=state.injection_flags,
        degraded=state.degraded,
    )


def _cursor(run: RunSummary) -> str:
    return base64.urlsafe_b64encode(f"{run.started_at.isoformat()}|{run.run_id}".encode()).decode()


def _position(cursor: str | None) -> tuple[datetime, str] | None:
    if cursor is None:
        return None
    try:
        at, _, run_id = base64.urlsafe_b64decode(cursor.encode()).decode().partition("|")
        return datetime.fromisoformat(at), run_id
    except (ValueError, binascii.Error):
        raise Refused("that cursor is not one of ours", status=400) from None


@router.get("")
async def runs(
    svc: ServiceDep,
    caller: Caller,
    status: RunStatus | None = None,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> RunPage:
    """This tenant's runs, newest first."""
    need(caller, Scope.READ_ORDERS)
    found = await svc.foreman.deps.store.runs(
        caller.tenant_id, status=status, after=_position(cursor), limit=limit + 1
    )
    more = len(found) > limit
    shown = found[:limit]
    return RunPage(runs=shown, next_cursor=_cursor(shown[-1]) if more else None)


@router.get("/{run_id}")
async def run(run_id: str, svc: ServiceDep, caller: Caller) -> RunView:
    """One run, line by line, with the rule behind each decision."""
    need(caller, Scope.READ_ORDERS)
    return view(await svc.foreman.deps.store.load(run_id, tenant_id=caller.tenant_id))


@router.get("/{run_id}/trace")
async def trace(run_id: str, svc: ServiceDep, caller: Caller) -> dict[str, Any]:
    """Every span, as it was written. Personal data was taken out before that."""
    need(caller, Scope.READ_ORDERS)
    await svc.foreman.deps.store.load(run_id, tenant_id=caller.tenant_id)
    spans = await asyncio.to_thread(svc.foreman.spans, caller.tenant_id, run_id)
    return {"run_id": run_id, "spans": [s.model_dump(mode="json") for s in spans]}


@router.post("/{run_id}/resume", status_code=202)
async def resume(run_id: str, svc: ServiceDep, caller: Caller) -> dict[str, Any]:
    """Carry on a run whose process stopped, from its last checkpoint."""
    need(caller, Scope.WRITE_ESCALATIONS)
    state = await svc.foreman.deps.store.load(run_id, tenant_id=caller.tenant_id)
    if state.status is not RunStatus.RUNNING:
        raise PermanentError(f"{run_id} is {state.status}, so there is nothing to carry on")
    if run_id not in svc.queue:
        svc.queue.admit(caller.tenant_id)
        svc.carry_on(caller.tenant_id, run_id)
    return {"run_id": run_id, "status": state.status, "events_url": f"/runs/{run_id}/events"}
