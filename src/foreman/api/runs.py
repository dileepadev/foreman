"""Starting a run, and watching one.

The request does not own the work. A run is on disk before the caller hears about it,
and a stream is a view of it: closing the stream changes nothing.
"""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import APIRouter, Header, Query, Request, Response
from pydantic import AfterValidator, BaseModel, ConfigDict
from sse_starlette import EventSourceResponse, ServerSentEvent

from foreman.api.context import Caller, Service, ServiceDep, admit_stream, need, open_stream
from foreman.core.errors import ConflictError
from foreman.core.jsonsafe import dumps
from foreman.models.agent_state import AgentState, RunLimits, RunStatus
from foreman.models.tenancy import Principal, Scope
from foreman.runtime.protocol import RunRequest, new_run_id
from foreman.runtime.store import RunNotFound
from foreman.security.guardrails.input import check_identifier

__all__ = ["HEARTBEAT_SECONDS", "router"]

router = APIRouter(prefix="/runs", tags=["runs"])

#: Often enough that a proxy does not take a quiet stream for a dead one.
HEARTBEAT_SECONDS = 15


def _identifier(value: str) -> str:
    if problem := check_identifier(value):
        raise ValueError(problem)
    return value


Identifier = Annotated[str, AfterValidator(_identifier)]


class StartRun(BaseModel):
    model_config = ConfigDict(extra="forbid")

    po_number: Identifier
    confirmation_id: Identifier


class RunStarted(BaseModel):
    run_id: str
    status: RunStatus
    #: False when the same ``Idempotency-Key`` had already started this run.
    created: bool
    url: str
    events_url: str


def _run_id(caller: Principal, key: str | None) -> str:
    """The same key from the same tenant always names the same run."""
    if key is None:
        return new_run_id()
    return f"run_{hashlib.sha256(f'{caller.tenant_id}\x1f{key}'.encode()).hexdigest()[:16]}"


async def _existing(svc: Service, run_id: str, caller: Principal) -> AgentState | None:
    try:
        return await svc.foreman.deps.store.load(run_id, tenant_id=caller.tenant_id)
    except RunNotFound:
        return None


@router.post("", status_code=202, response_model=RunStarted)
async def start(
    body: StartRun,
    request: Request,
    response: Response,
    svc: ServiceDep,
    caller: Caller,
    idempotency_key: Annotated[str | None, Header(min_length=8, max_length=255)] = None,
) -> RunStarted | EventSourceResponse:
    """Start a run. With ``Accept: text/event-stream``, the answer is its events."""
    run_id = _run_id(caller, idempotency_key)
    before = await _existing(svc, run_id, caller) if idempotency_key else None
    if before is not None:
        if (before.po_number, before.confirmation_id) != (body.po_number, body.confirmation_id):
            raise ConflictError("this Idempotency-Key was used for a different run")
        status = before.status
    else:
        svc.queue.admit(caller.tenant_id)
        await svc.quota.check(caller.tenant_id)
        limits = RunLimits(
            max_steps=svc.settings.max_steps, max_tokens=svc.settings.max_tokens_per_run
        )
        handle = await svc.runtime.open(
            RunRequest(
                po_number=body.po_number,
                confirmation_id=body.confirmation_id,
                caller=caller,
                limits=limits,
                run_id=run_id,
            )
        )
        svc.carry_on(caller.tenant_id, run_id)
        status = handle.status
    if "text/event-stream" in request.headers.get("accept", ""):
        return _stream(svc, run_id, caller, after=0)
    url = f"/runs/{run_id}"
    response.status_code = 200 if before else 202
    response.headers["Location"] = url
    return RunStarted(
        run_id=run_id,
        status=status,
        created=before is None,
        url=url,
        events_url=f"{url}/events",
    )


@router.get("/{run_id}/events", response_model=None)
async def events(
    run_id: str,
    svc: ServiceDep,
    caller: Caller,
    after: Annotated[int, Query(ge=0)] = 0,
    last_event_id: Annotated[str | None, Header()] = None,
) -> EventSourceResponse | Response:
    """What the run did and is doing. ``Last-Event-ID`` picks up where a stream broke off."""
    need(caller, Scope.READ_ORDERS)
    store = svc.foreman.deps.store
    await store.load(run_id, tenant_id=caller.tenant_id)
    if last_event_id is not None and last_event_id.isascii() and last_event_id.isdigit():
        after = int(last_event_id)
    seen = await store.events(run_id)
    if seen and seen[-1].is_last and seen[-1].seq <= after:
        # Nothing more is coming, and 204 is how a browser is told to stop asking.
        return Response(status_code=204)
    return _stream(svc, run_id, caller, after=after)


def _stream(svc: Service, run_id: str, caller: Principal, *, after: int) -> EventSourceResponse:
    admit_stream(svc, caller.tenant_id)

    async def body() -> AsyncIterator[ServerSentEvent]:
        with open_stream(svc, caller.tenant_id):
            async for event in svc.foreman.deps.store.follow(run_id, after=after):
                yield ServerSentEvent(
                    data=dumps({"run_id": run_id, "at": event.at, **event.data}),
                    event=event.type,
                    id=str(event.seq),
                )

    return EventSourceResponse(
        body(),
        ping=HEARTBEAT_SECONDS,
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.post("/{run_id}/cancel", status_code=202)
async def cancel(run_id: str, svc: ServiceDep, caller: Caller) -> dict[str, object]:
    """Stop a run that is in progress. What it has already written stays written."""
    need(caller, Scope.WRITE_ESCALATIONS)
    await svc.foreman.deps.store.load(run_id, tenant_id=caller.tenant_id)
    await svc.queue.cancel(run_id)
    # It may have been waiting for a place, or belong to another process. Either way the
    # record has to say so, or the run would be picked up again.
    handle = await svc.runtime.cancel(run_id)
    return {"run_id": run_id, "status": handle.status}
