"""A write that was sent and never answered. It is neither done nor failed, and says so."""

from __future__ import annotations

import httpx
import pytest

from foreman.connectors.mocks.base import Fault
from foreman.core.errors import ConflictError, OutcomeUnknown
from foreman.models.agent_state import HumanDecision, LineStatus, RunStatus
from foreman.runtime.steps import MAY_BE_WRITTEN
from foreman.scenarios import SCENARIOS
from foreman.utils.clock import FakeClock
from tests.support import BUYER, Ran, app_for, native, request_for

ORDER = SCENARIOS["happy-path"]


class DownOnceWritten(Fault):
    """The ERP stops answering reads as soon as somebody has written to it."""

    seen: bool = False

    def matches(self, request: httpx.Request) -> bool:
        self.seen = self.seen or request.method == "POST"
        return self.seen and super().matches(request)


async def _run(*faults: Fault) -> tuple[Ran, FakeClock]:
    clock = FakeClock()
    app = app_for(ORDER, clock=clock)
    app.mocks.erp.faults.extend(faults)
    handle = await native(app).start(request_for(ORDER))
    return Ran(app, handle, await app.deps.store.load(handle.run_id)), clock


def _lost(times: int) -> Fault:
    return Fault("drop_response", path_contains="/confirm", method="POST", times=times)


def _decision(verdict: str, line: str) -> HumanDecision:
    return HumanDecision.model_validate(
        {"reviewer": BUYER, "verdict": verdict, "line_ids": (line,), "note": "Not wanted."}
    )


async def _gone_quiet() -> tuple[Ran, FakeClock, str]:
    """Answers to writes are lost, and then the ERP cannot be asked about them either."""
    ran, clock = await _run(DownOnceWritten("status", method="GET", times=1000), _lost(1000))
    unsure = [n for n, line in ran.state.line_states.items() if line.unanswered]
    assert unsure, "every line was answered for"
    assert unsure[0] in ran.ledger(), "it was not written, so there is nothing to find"
    return ran, clock, unsure[0]


async def test_one_lost_answer_is_asked_for_again() -> None:
    ran, _ = await _run(_lost(1))
    assert ran.state.status is RunStatus.COMPLETED
    assert ran.writes == 3


async def test_when_no_answer_ever_comes_the_erp_is_asked_what_it_holds() -> None:
    fault = Fault("drop_response", path_contains="/lines/L1/confirm", method="POST", times=1000)
    ran, _ = await _run(fault)
    line = ran.state.line_states["L1"]
    assert fault.times < 999, "the write was not tried again"
    assert line.status is LineStatus.CONFIRMED
    assert line.confirmation_no
    assert not line.unanswered
    assert ran.writes == 3


async def test_the_reviewer_is_told_that_it_may_be_written() -> None:
    ran, _, line_id = await _gone_quiet()
    line = ran.state.line_states[line_id]
    assert line.status is LineStatus.ESCALATED
    assert line.unanswered
    assert line.summary.startswith(MAY_BE_WRITTEN)
    review = await ran.app.deps.reviews.get("demo", line.review_id or "")
    assert review is not None
    # In our words and in front, whatever the model wrote.
    assert review.summary.startswith(MAY_BE_WRITTEN)


async def test_the_audit_log_does_not_call_it_a_failure() -> None:
    ran, _, _ = await _gone_quiet()
    entries = ran.app.deps.audit.find(
        action="tool:confirm_order_line", run_id=ran.state.run_id, decision="unknown"
    )
    unanswered = [line for line in ran.state.line_states.values() if line.unanswered]
    assert len(entries) == len(unanswered) > 0


async def test_it_cannot_be_rejected_while_nobody_can_say() -> None:
    ran, _, line_id = await _gone_quiet()
    with pytest.raises(ConflictError, match="cannot say yet"):
        await native(ran.app).resume(ran.state.run_id, _decision("reject", line_id))
    state = await ran.app.deps.store.load(ran.state.run_id)
    assert state.line_states[line_id].status is LineStatus.ESCALATED


async def test_it_cannot_be_rejected_once_the_erp_says_it_is_there() -> None:
    ran, clock, line_id = await _gone_quiet()
    ran.app.mocks.erp.faults.clear()
    clock.advance(60)
    with pytest.raises(ConflictError, match="already recorded in the ERP as CNF-"):
        await native(ran.app).resume(ran.state.run_id, _decision("reject", line_id))


async def test_approving_it_finds_the_first_write_and_makes_no_second() -> None:
    ran, clock, line_id = await _gone_quiet()
    before = ran.writes
    ran.app.mocks.erp.faults.clear()
    clock.advance(60)
    await native(ran.app).resume(ran.state.run_id, _decision("approve", line_id))
    line = (await ran.app.deps.store.load(ran.state.run_id)).line_states[line_id]
    assert line.status is LineStatus.CONFIRMED
    assert not line.unanswered
    assert line.confirmation_no
    assert ran.writes == before


async def test_it_can_be_rejected_once_the_erp_says_it_is_not_there() -> None:
    # The request times out and never arrives, which looks the same from here.
    ran, clock = await _run(Fault("timeout", path_contains="/confirm", method="POST", times=1000))
    assert ran.writes == 0
    line_id = next(n for n, line in ran.state.line_states.items() if line.unanswered)
    ran.app.mocks.erp.faults.clear()
    clock.advance(60)
    await native(ran.app).resume(ran.state.run_id, _decision("reject", line_id))
    line = (await ran.app.deps.store.load(ran.state.run_id)).line_states[line_id]
    assert line.status is LineStatus.REJECTED


async def test_a_refusal_to_work_is_not_a_mystery() -> None:
    """503 says that nothing was done, so nobody is sent to look for it."""
    ran, _ = await _run(
        Fault("status", path_contains="/confirm", method="POST", status=503, times=1000)
    )
    assert ran.writes == 0
    assert not any(line.unanswered for line in ran.state.line_states.values())
    assert not any(MAY_BE_WRITTEN in line.summary for line in ran.state.line_states.values())


@pytest.mark.parametrize(
    ("error", "unknown"),
    [
        (httpx.ReadTimeout("x"), True),
        (httpx.RemoteProtocolError("x"), True),
        (httpx.ConnectError("x"), False),
        (httpx.ConnectTimeout("x"), False),
    ],
    ids=lambda value: type(value).__name__,
)
async def test_only_a_request_that_left_can_have_been_carried_out(
    error: httpx.TransportError, unknown: bool
) -> None:
    app = app_for(ORDER)

    async def broken(*_: object, **__: object) -> httpx.Response:
        raise error

    app.systems.erp._http.request = broken  # type: ignore[method-assign]
    with pytest.raises(Exception, match="erp") as caught:
        await app.systems.erp._request("POST", "/orders/PO-1001/lines/L1/confirm")
    assert isinstance(caught.value, OutcomeUnknown) is unknown
