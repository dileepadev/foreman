"""What makes something a runtime. Every implementation passes all of it.

Two engines that schedule differently are fine. Two that decide differently would be two
products. See ``docs/agent-architecture.md`` section 10.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from foreman.bootstrap import Foreman, Paths
from foreman.core.errors import BudgetExceeded, ConflictError, PermanentError, PolicyViolation
from foreman.models.agent_state import AgentState, HumanDecision, RunLimits, RunStatus, StopReason
from foreman.models.tenancy import Principal
from foreman.obs.tracing import Span, SpanKind
from foreman.providers.base import StepKind
from foreman.providers.mock import MockProvider, Turn
from foreman.runtime.protocol import Runtime
from foreman.runtime.steps import Steps
from foreman.scenarios import SCENARIOS
from foreman.scenarios.model import competent_model
from foreman.utils.clock import FakeClock
from tests.support import BUYER, MANAGER, STRANGER, VIEWER, app_for, request_for

Make = Callable[..., tuple[Foreman, Runtime]]


@pytest.fixture(params=["native", "langgraph"])
def make(request: pytest.FixtureRequest) -> Make:
    if request.param == "langgraph":
        pytest.importorskip("langgraph")

    def build(name: str, **options: Any) -> tuple[Foreman, Runtime]:
        app = app_for(SCENARIOS[name], runtime=request.param, **options)
        assert app.runtime.name == request.param
        return app, app.runtime

    return build


async def play(name: str, runtime: Runtime, **options: Any) -> AgentState:
    scenario = SCENARIOS[name]
    for _ in range(scenario.deliveries):
        handle = await runtime.start(request_for(scenario, **options))
    return await runtime.state(handle.run_id)


def approve(reviewer: Principal = BUYER, *lines: str, **extra: Any) -> HumanDecision:
    return HumanDecision(
        verdict=extra.pop("verdict", "approve"), reviewer=reviewer, line_ids=lines or None, **extra
    )


def tools_of(state: AgentState) -> list[tuple[str, str]]:
    return [
        (call.name, str(call.arguments.get("line_id", "")))
        for step in state.steps
        for call in step.calls
    ]


def written(app: Foreman, po_number: str) -> dict[str, tuple[int, str]]:
    return {r["line"]: (r["qty"], str(r["price"])) for r in app.mocks.ledger.for_order(po_number)}


# --- The same decisions -------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(SCENARIOS))
async def test_every_scenario_ends_the_same_way(name: str, make: Make) -> None:
    want = SCENARIOS[name].expected
    app, runtime = make(name)
    state = await play(name, runtime)
    assert (state.status, state.stop_reason) == (want.status, want.stop_reason)
    assert {k: v.status for k, v in state.line_states.items()} == want.lines
    assert written(app, SCENARIOS[name].po_number) == {
        k: (q, str(p)) for k, (q, p) in want.written.items()
    }


@pytest.mark.parametrize("name", sorted(SCENARIOS))
async def test_the_same_tools_are_called_in_the_same_order(name: str) -> None:
    pytest.importorskip("langgraph")
    found = []
    for engine in ("native", "langgraph"):
        state = await play(name, app_for(SCENARIOS[name], runtime=engine).runtime)
        steps = [s.name for s in state.steps]
        found.append((tools_of(state), steps, state.tokens_used, state.stop_reason))
    assert found[0] == found[1]


async def test_every_run_leaves_a_trace_in_the_same_shape(make: Make) -> None:
    app, runtime = make("price-variance")
    state = await play("price-variance", runtime)
    spans = app.spans("demo", state.run_id)
    for span in spans:
        Span.model_validate(span.model_dump())
    kinds = {s.kind for s in spans}
    assert {
        SpanKind.RUN,
        SpanKind.AGENT_STEP,
        SpanKind.LLM_CALL,
        SpanKind.TOOL_CALL,
        SpanKind.RULE_EVAL,
    } <= kinds
    (root,) = [s for s in spans if s.kind is SpanKind.RUN]
    assert root.attributes["runtime"] == runtime.name
    assert root.attributes["stop_reason"] == state.stop_reason
    known = {s.span_id for s in spans}
    assert all(s.parent_span_id in known for s in spans if s is not root)


# --- Stopping --------------------------------------------------------------------------------


async def test_the_limits_stop_it(make: Make) -> None:
    for limits, reason in (
        (RunLimits(max_steps=3), StopReason.MAX_STEPS),
        (RunLimits(max_tokens=10), StopReason.MAX_TOKENS),
    ):
        app, runtime = make("happy-path")
        state = await play("happy-path", runtime, limits=limits)
        assert (state.status, state.stop_reason) == (RunStatus.ESCALATED, reason)
        assert app.mocks.ledger.for_order("PO-1001") == []


async def test_going_round_in_circles_stops_it(make: Make) -> None:
    def ask(*_: Any) -> Turn:
        return Turn(calls=[("get_purchase_order", {"po_number": "PO-1001"})])

    _, runtime = make("happy-path", script={**competent_model(), StepKind.DECIDE: ask})
    state = await play("happy-path", runtime)
    assert state.stop_reason is StopReason.CYCLE_DETECTED
    assert not state.pending_lines


async def test_the_budget_stops_it_before_the_call(make: Make) -> None:
    app, runtime = make("happy-path")
    asked: list[StepKind] = []

    class Guarded(MockProvider):
        async def complete(self, *args: Any, **options: Any) -> Any:
            step = options["options"].step
            if step is StepKind.DECIDE:
                raise BudgetExceeded("spent", scope="run", spent_cents=10, limit_cents=10)
            asked.append(step)
            return await super().complete(*args, **options)

    app.deps.model = Guarded(competent_model())
    state = await play("happy-path", app.runtime)
    assert state.stop_reason is StopReason.BUDGET_EXCEEDED
    assert state.status is RunStatus.ESCALATED
    assert StepKind.DECIDE not in asked
    assert app.mocks.ledger.for_order("PO-1001") == []
    assert runtime.name == app.runtime.name


async def test_cancelling_ends_it_for_good(make: Make, monkeypatch: pytest.MonkeyPatch) -> None:
    waiting = asyncio.Event()

    async def hang(*_: Any, **__: Any) -> None:
        waiting.set()
        await asyncio.sleep(60)

    monkeypatch.setattr(Steps, "reason", hang)
    _, runtime = make("happy-path")
    request = request_for(SCENARIOS["happy-path"])
    task = asyncio.create_task(runtime.start(request))
    async with asyncio.timeout(10):
        await waiting.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await runtime.state(request.run_id)).status is RunStatus.CANCELLED


# --- Authority --------------------------------------------------------------------------------


async def test_no_write_goes_out_unchecked(make: Make) -> None:
    app, runtime = make("price-variance")
    state = await play("price-variance", runtime)
    writes = [
        s
        for s in app.spans("demo", state.run_id)
        if s.kind is SpanKind.TOOL_CALL and s.attributes.get("mutates")
    ]
    assert writes
    checked = app.deps.audit.find(run_id=state.run_id, decision="allowed")
    assert len(checked) >= len(writes)
    assert all(s.attributes.get("idempotency_key") for s in writes)


async def test_a_caller_without_the_rights_starts_nothing(make: Make) -> None:
    app, runtime = make("happy-path")
    with pytest.raises(PolicyViolation):
        await play("happy-path", runtime, caller=VIEWER)
    assert await app.deps.store.runs("demo") == []


# --- Waiting for a person ----------------------------------------------------------------------


async def test_an_approval_writes_what_was_reviewed(make: Make) -> None:
    app, runtime = make("price-variance")
    state = await play("price-variance", runtime)
    assert "L1" not in written(app, "PO-1002")
    handle = await runtime.resume(state.run_id, approve())
    assert handle.status is RunStatus.COMPLETED
    assert written(app, "PO-1002")["L1"] == (1000, "8.336")
    with pytest.raises(PermanentError):
        await runtime.resume(state.run_id, approve(verdict="reject"))
    assert len(written(app, "PO-1002")) == 2


async def test_a_refused_decision_leaves_the_question_open_for_the_next_person(
    make: Make,
) -> None:
    app, runtime = make("price-variance")
    state = await play("price-variance", runtime)
    robot = BUYER.model_copy(update={"kind": "service"})
    for reviewer in (robot, VIEWER):
        with pytest.raises(PolicyViolation):
            await runtime.resume(state.run_id, approve(reviewer))
        assert (await runtime.state(state.run_id)).status is RunStatus.ESCALATED
    with pytest.raises(PermanentError):
        await runtime.resume(state.run_id, approve(STRANGER))
    # The answer that counts is the one that was allowed, and not the first that was given.
    handle = await runtime.resume(state.run_id, approve(MANAGER, verdict="reject", note="too dear"))
    assert handle.status is RunStatus.COMPLETED
    assert "L1" not in written(app, "PO-1002")


async def test_lines_are_decided_one_at_a_time(make: Make) -> None:
    app, runtime = make("happy-path")
    state = await play("happy-path", runtime, limits=RunLimits(max_steps=3))
    lines = sorted(state.line_states)
    assert len(lines) == 3
    for index, line_id in enumerate(lines, start=1):
        handle = await runtime.resume(state.run_id, approve(BUYER, line_id))
        done = index == len(lines)
        assert handle.status is (RunStatus.COMPLETED if done else RunStatus.ESCALATED)
        assert len(written(app, "PO-1001")) == index


async def test_two_people_deciding_at_once_write_once(make: Make) -> None:
    app, runtime = make("price-variance")
    state = await play("price-variance", runtime)
    outcomes = await asyncio.gather(
        *(runtime.resume(state.run_id, approve(who)) for who in (BUYER, MANAGER)),
        return_exceptions=True,
    )
    failed = [o for o in outcomes if isinstance(o, BaseException)]
    assert len(failed) <= 1
    assert all(isinstance(f, ConflictError | PermanentError) for f in failed), failed
    assert len(app.mocks.ledger.for_order("PO-1002")) == 2
    assert (await runtime.state(state.run_id)).status is RunStatus.COMPLETED


# --- Outliving the process ------------------------------------------------------------------------


async def test_a_decision_can_come_after_a_restart(make: Make, tmp_path: Path) -> None:
    paths = Paths.under(tmp_path)
    _, runtime = make("price-variance", paths=paths)
    run_id = (await play("price-variance", runtime)).run_id
    later = FakeClock()
    later.advance(2 * 86_400)
    app, again = make("price-variance", paths=paths, clock=later)
    handle = await again.resume(run_id, approve())
    assert handle.status is RunStatus.COMPLETED
    assert len(written(app, "PO-1002")) == 2


@pytest.mark.parametrize("where", ["extract", "reconcile", "reason", "act", "observe"])
async def test_a_crash_anywhere_ends_as_if_it_had_not_happened(
    make: Make, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    whole, engine = make("price-variance")
    expected = await play("price-variance", engine)

    paths = Paths.under(tmp_path)
    app, runtime = make("price-variance", paths=paths)
    request = request_for(SCENARIOS["price-variance"])
    with monkeypatch.context() as patch:

        async def crash(*_: Any, **__: Any) -> None:
            raise RuntimeError("the process died here")

        patch.setattr(Steps, where, crash)
        with pytest.raises(RuntimeError):
            await runtime.start(request)
    assert (await runtime.state(request.run_id)).status is RunStatus.RUNNING

    app, again = make("price-variance", paths=paths)
    await again.recover(request.run_id)
    state = await again.state(request.run_id)
    assert (state.status, state.stop_reason) == (expected.status, expected.stop_reason)
    assert {k: (v.status, v.summary) for k, v in state.line_states.items()} == {
        k: (v.status, v.summary) for k, v in expected.line_states.items()
    }
    assert written(app, "PO-1002") == written(whole, "PO-1002")
    assert len(app.mocks.ledger.for_order("PO-1002")) == 1
    assert len(await app.deps.reviews.items("demo", run_id=request.run_id)) == 1


async def test_a_run_can_move_from_one_runtime_to_the_other(tmp_path: Path) -> None:
    pytest.importorskip("langgraph")
    for first, second in (("native", "langgraph"), ("langgraph", "native")):
        paths = Paths.under(tmp_path / first)
        scenario = SCENARIOS["price-variance"]
        state = await play("price-variance", app_for(scenario, paths=paths, runtime=first).runtime)
        app = app_for(scenario, paths=paths, runtime=second)
        handle = await app.runtime.resume(state.run_id, approve())
        assert handle.status is RunStatus.COMPLETED
        assert len(written(app, "PO-1002")) == 2


async def test_one_that_was_opened_is_carried_on_by_recover(make: Make) -> None:
    _, runtime = make("happy-path")
    handle = await runtime.open(request_for(SCENARIOS["happy-path"]))
    assert handle.status is RunStatus.RUNNING
    assert (await runtime.recover(handle.run_id)).status is RunStatus.COMPLETED


async def test_one_that_is_given_up_on_goes_to_a_person(make: Make) -> None:
    app, runtime = make("happy-path")
    handle = await runtime.open(request_for(SCENARIOS["happy-path"]))
    ended = await runtime.abandon(handle.run_id, "it failed 3 times")
    assert (ended.status, ended.stop_reason) == (RunStatus.FAILED, StopReason.ERROR)
    assert app.mocks.ledger.for_order("PO-1001") == []
    # It has ended. Doing it again changes nothing.
    assert (await runtime.cancel(handle.run_id)).status is RunStatus.FAILED
