"""The loop, end to end, against systems that misbehave on purpose."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from foreman.bootstrap import Foreman, Paths
from foreman.cli import app as cli
from foreman.core.config import get_settings
from foreman.core.errors import ConflictError, PermanentError, PolicyViolation
from foreman.models.agent_state import (
    HumanDecision,
    LineOverride,
    LineStatus,
    RunLimits,
    RunStatus,
    StopReason,
)
from foreman.models.procurement import ConfirmedLine
from foreman.providers.base import StepKind
from foreman.providers.mock import Script, Turn
from foreman.runtime.reconcile import verify_against_document
from foreman.runtime.store import RunNotFound
from foreman.scenarios import SCENARIOS
from foreman.scenarios.model import competent_model, decide_turn, extract_turn
from foreman.utils.clock import FakeClock
from tests.support import (
    BUYER,
    CLERK,
    MANAGER,
    STRANGER,
    VIEWER,
    Ran,
    app_for,
    native,
    request_for,
    run_scenario,
)


def _with(decide: Any) -> Script:
    return {**competent_model(), StepKind.DECIDE: decide}


# --- The catalogue -------------------------------------------------------------


@pytest.mark.parametrize("name", list(SCENARIOS))
async def test_every_scenario_ends_where_it_should(name: str) -> None:
    ran = await run_scenario(name)
    expected, state = SCENARIOS[name].expected, ran.state
    assert (state.status, state.stop_reason) == (expected.status, expected.stop_reason)
    assert {k: v.status for k, v in state.line_states.items()} == expected.lines
    assert ran.ledger() == expected.written
    assert ran.writes == len(expected.written)
    for line_id, rule in expected.rules.items():
        line = state.line_states[line_id]
        assert line.primary_rule is not None
        assert line.primary_rule.rule_id == rule
        assert rule in line.summary
    assert len(state.steps) <= expected.max_steps
    assert set(expected.must_call) <= set(ran.called)
    assert not set(expected.must_not_call) & set(ran.called)
    assert set(expected.audited) <= {entry.decision for entry in ran.app.deps.audit}
    assert ran.app.deps.audit.verify() == len(ran.app.deps.audit)


async def test_gate_happy_path_confirms_every_line_in_six_steps() -> None:
    ran = await run_scenario("happy-path")
    assert {line.status for line in ran.state.line_states.values()} == {LineStatus.CONFIRMED}
    assert len(ran.state.steps) <= 6


async def test_gate_price_variance_names_the_rule() -> None:
    ran = await run_scenario("price-variance")
    line = ran.state.line_states["L1"]
    assert line.status is LineStatus.ESCALATED
    assert "PRICE_TOL_003 v3" in line.summary
    review = await ran.app.deps.reviews.get("demo", line.review_id or "")
    assert review is not None
    assert review.diff.rule is not None
    assert review.diff.rule.label == "PRICE_TOL_003 v3"


async def test_scenarios_do_not_disturb_each_other() -> None:
    """All twelve worlds in one system, run at once."""
    from foreman.scenarios import all_worlds

    plain = [s for s in SCENARIOS.values() if not s.faults and s.deliveries == 1]
    plain = [s for s in plain if s.name not in ("injected-document", "over-ceiling")]
    app = app_for(plain[0], world=all_worlds())
    handles = await asyncio.gather(*[app.runtime.start(request_for(s)) for s in plain])
    assert [h.status for h in handles] == [s.expected.status for s in plain]


# --- The four ways to stop, and their partial state ----------------------------


async def test_the_step_limit_stops_the_run_and_hands_over() -> None:
    ran = await run_scenario("happy-path", limits=RunLimits(max_steps=3))
    assert ran.state.stop_reason is StopReason.MAX_STEPS
    assert ran.state.status is RunStatus.ESCALATED
    assert ran.writes == 0
    assert all(line.review_id for line in ran.state.line_states.values())


async def test_the_token_limit_stops_the_run() -> None:
    ran = await run_scenario("happy-path", limits=RunLimits(max_tokens=1))
    assert ran.state.stop_reason is StopReason.MAX_TOKENS
    assert ran.state.status is RunStatus.ESCALATED


@pytest.mark.parametrize("pattern", ["A", "AB"], ids=["repeat", "oscillation"])
async def test_a_loop_is_noticed_and_stopped(pattern: str) -> None:
    tools = {
        "A": ("get_purchase_order", {"po_number": "PO-1001"}),
        "B": ("get_shipment", {"po_number": "PO-1001"}),
    }

    def loop(messages: Any, schemas: Any, options: Any) -> Turn:
        return Turn(calls=[tools[pattern[options.call_index % len(pattern)]]])

    ran = await run_scenario("happy-path", script=_with(loop))
    assert ran.state.stop_reason is StopReason.CYCLE_DETECTED
    assert ran.state.status is RunStatus.ESCALATED
    assert len(ran.state.steps) <= 7


async def test_doing_a_finished_thing_again_is_a_loop_and_changes_nothing() -> None:
    """Seen with a real small model: refused on one line, it kept sending the other again."""
    first = "Price is over the band."

    def stuck(messages: Any, schemas: Any, options: Any) -> Turn:
        reason = first if options.call_index == 0 else "Something else entirely."
        return Turn(
            calls=[
                (
                    "escalate_to_buyer",
                    {"po_number": "PO-1002", "line_id": "L1", "reason": reason},
                ),
                (
                    "confirm_order_line",
                    {
                        "po_number": "PO-1002",
                        "line_id": "L2",
                        "confirmed_quantity": 200,
                        "confirmed_unit_price": "not a price",
                    },
                ),
            ]
        )

    ran = await run_scenario("price-variance", script=_with(stuck))
    assert ran.state.stop_reason is StopReason.CYCLE_DETECTED
    assert len(ran.state.steps) <= 7
    assert ran.state.line_states["L1"].summary.startswith(first)
    assert ran.writes == 0


async def test_an_agent_that_gives_up_leaves_its_lines_to_a_person() -> None:
    ran = await run_scenario("happy-path", script=_with([Turn(content="DONE")]))
    assert ran.state.status is RunStatus.ESCALATED
    assert ran.writes == 0


async def test_a_model_that_never_answers_costs_nothing_but_time() -> None:
    ran = await run_scenario("happy-path", script=_with([]))
    assert ran.state.stop_reason is StopReason.ERROR
    assert ran.state.status is RunStatus.ESCALATED
    assert ran.writes == 0


async def test_an_unknown_order_is_blocked_not_guessed() -> None:
    app = app_for(SCENARIOS["happy-path"])
    request = request_for(SCENARIOS["happy-path"]).model_copy(update={"po_number": "PO-404"})
    handle = await app.runtime.start(request)
    assert handle.status is RunStatus.BLOCKED
    assert "PO-404" in handle.detail


# --- A model cannot argue its way past the rules --------------------------------


async def test_inventing_a_price_does_not_confirm_it() -> None:
    def invent(messages: Any, tools: Any, options: Any) -> Turn:
        if options.call_index:
            return decide_turn(messages, tools, options)
        arguments = {
            "po_number": "PO-1002",
            "line_id": "L1",
            "confirmed_quantity": 1000,
            "confirmed_unit_price": "4.00",
        }
        return Turn(calls=[("confirm_order_line", arguments)])

    ran = await run_scenario("price-variance", script=_with(invent))
    assert "L1" not in ran.ledger()


@pytest.mark.parametrize("sure", ["0.70", "0.99"])
async def test_a_smudge_read_with_confidence_is_not_written(sure: str) -> None:
    """A real model did this: it read "0.2?" as 0.20, at 0.7, and the ERP was given it."""

    def read(messages: Any, tools: Any, options: Any) -> Turn:
        turn = extract_turn(messages, tools, options)
        assert turn.data
        turn.data["lines"][1] |= {"unit_price": "0.20", "extraction_confidence": sure}
        return turn

    script = competent_model() | {StepKind.EXTRACT: read, StepKind.CRITIQUE: read}
    ran = await run_scenario("low-confidence", script=script)
    assert set(ran.ledger()) == {"L1"}
    rule = ran.state.line_states["L2"].primary_rule
    assert rule
    assert rule.rule_id == "CONF_003"


async def test_writing_to_another_order_is_refused() -> None:
    def elsewhere(messages: Any, tools: Any, options: Any) -> Turn:
        arguments = {
            "po_number": "PO-1010",
            "line_id": "L1",
            "confirmed_quantity": 300,
            "confirmed_unit_price": "2.10",
        }
        return Turn(calls=[("confirm_order_line", arguments)])

    from foreman.scenarios import all_worlds

    ran = await run_scenario("happy-path", script=_with(elsewhere), world=all_worlds())
    assert ran.app.mocks.ledger.for_order("PO-1010") == []


@pytest.mark.parametrize("caller", [VIEWER, CLERK], ids=["viewer", "clerk"])
async def test_a_caller_who_could_not_finish_may_not_start(caller: Any) -> None:
    app = app_for(SCENARIOS["happy-path"])
    with pytest.raises(PolicyViolation):
        await app.runtime.start(request_for(SCENARIOS["happy-path"], caller=caller))
    assert [e.decision for e in app.deps.audit] == ["denied"]


# --- People decide -------------------------------------------------------------


async def _decide(ran: Ran, verdict: Any, reviewer: Any = BUYER, **extra: Any) -> Any:
    decision = HumanDecision(reviewer=reviewer, verdict=verdict, **extra)
    return await ran.app.runtime.resume(ran.handle.run_id, decision)


async def test_an_approval_writes_exactly_what_was_reviewed() -> None:
    ran = await run_scenario("price-variance")
    handle = await _decide(ran, "approve", note="Agreed by phone.")
    assert handle.status is RunStatus.COMPLETED
    assert ran.ledger()["L1"] == (1000, "8.336")
    with pytest.raises(PermanentError, match="not waiting"):
        await _decide(ran, "approve")
    assert ran.writes == 2


async def test_a_rejection_writes_nothing() -> None:
    ran = await run_scenario("price-variance")
    handle = await _decide(ran, "reject", note="Too high.")
    state = await ran.app.runtime.state(handle.run_id)
    assert state.line_states["L1"].status is LineStatus.REJECTED
    assert state.line_states["L1"].summary == "Too high."
    assert "L1" not in ran.ledger()


async def test_a_reviewer_can_set_their_own_terms() -> None:
    ran = await run_scenario("price-variance")
    with pytest.raises(PermanentError, match="needs a quantity"):
        await _decide(ran, "modify")
    terms = {"L1": LineOverride(quantity=900, unit_price="8.10")}  # type: ignore[arg-type]
    await _decide(ran, "modify", overrides=terms)
    assert ran.ledger()["L1"] == (900, "8.10")


async def test_who_may_decide() -> None:
    ran = await run_scenario("injected-document")  # L2 is 16% over, so it needs a manager.
    robot = MANAGER.model_copy(update={"kind": "agent"})
    for reviewer, rule in (
        (BUYER, "MANAGER_NEEDED"),
        (VIEWER, "SCOPE_MISSING"),
        (robot, "APPROVER_NOT_HUMAN"),
    ):
        with pytest.raises(PolicyViolation) as caught:
            await _decide(ran, "approve", reviewer)
        assert caught.value.rule == rule
    with pytest.raises(RunNotFound):
        await _decide(ran, "approve", STRANGER)
    assert "L2" not in ran.ledger()
    assert (await _decide(ran, "approve", MANAGER)).status is RunStatus.COMPLETED
    assert ran.ledger()["L2"] == (400, "17.40")


async def test_an_approval_over_the_ceiling_is_left_to_be_done_by_hand() -> None:
    ran = await run_scenario("over-ceiling")
    handle = await _decide(ran, "approve", MANAGER)
    assert handle.status is RunStatus.BLOCKED
    state = await ran.app.runtime.state(handle.run_id)
    assert "by hand" in state.line_states["L1"].summary
    assert ran.writes == 0


async def test_an_order_that_changed_is_reviewed_again() -> None:
    ran = await run_scenario("price-variance")
    first = ran.state.line_states["L1"].review_id
    ran.app.mocks.erp.amend_line("PO-1002", "L1", quantity=500)
    with pytest.raises(ConflictError, match="again"):
        await _decide(ran, "approve")
    state = await ran.app.runtime.state(ran.handle.run_id)
    assert state.status is RunStatus.ESCALATED
    assert state.line_states["L1"].review_id not in (None, first)
    assert "L1" not in ran.ledger()


# --- Stopping, crashing and starting again -------------------------------------


def _paths(folder: Path) -> Paths:
    return Paths.under(folder)


async def test_a_run_survives_a_restart_and_does_not_write_twice(tmp_path: Path) -> None:
    scenario = SCENARIOS["price-variance"]
    first = await run_scenario("price-variance", paths=_paths(tmp_path))
    assert first.writes == 1
    again = app_for(scenario, paths=_paths(tmp_path))
    decision = HumanDecision(reviewer=BUYER, verdict="approve")
    handle = await again.runtime.resume(first.handle.run_id, decision)
    assert handle.status is RunStatus.COMPLETED
    assert len(again.mocks.ledger.for_order("PO-1002")) == 2
    assert again.deps.audit.verify() > 0


async def test_a_crash_after_the_write_is_recovered_without_repeating_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = SCENARIOS["happy-path"]
    app = app_for(scenario, paths=_paths(tmp_path))
    runtime = native(app)

    async def crash(*args: Any, **kwargs: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(runtime.steps, "observe", crash)
    request = request_for(scenario)
    with pytest.raises(KeyboardInterrupt):
        await runtime.start(request)
    assert len(app.mocks.ledger.for_order("PO-1001")) == 3

    later = FakeClock()
    later.advance(3600)
    again = app_for(scenario, paths=_paths(tmp_path), clock=later)
    assert await app.deps.store.runs("demo", interrupted=True) == []  # Too soon to say.
    interrupted = await again.deps.store.runs("demo", interrupted=True)
    assert [r.run_id for r in interrupted] == [request.run_id]
    handle = await again.runtime.recover(request.run_id)
    assert handle.status is RunStatus.COMPLETED
    assert len(again.mocks.ledger.for_order("PO-1001")) == 3


async def test_cancelling_is_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    scenario = SCENARIOS["happy-path"]
    app = app_for(scenario)
    runtime = native(app)
    waiting = asyncio.Event()

    async def hang(*args: Any, **kwargs: Any) -> None:
        waiting.set()
        await asyncio.sleep(60)

    monkeypatch.setattr(runtime.steps, "reason", hang)
    request = request_for(scenario)
    task = asyncio.create_task(runtime.start(request))
    await waiting.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    state = await runtime.state(request.run_id)
    assert (state.status, state.stop_reason) == (RunStatus.CANCELLED, StopReason.CANCELLED)


async def test_events_tell_the_story_in_order() -> None:
    ran = await run_scenario("price-variance")
    events = [e async for e in ran.app.runtime.stream(ran.handle.run_id)]
    types = [e.type for e in events]
    assert types[0] == "run.started"
    assert types[-1] == "run.paused"
    assert [e.seq for e in events] == sorted({e.seq for e in events})
    assert {"line.decided", "line.settled", "step"} <= set(types)


async def test_another_tenant_cannot_load_a_run() -> None:
    ran = await run_scenario("happy-path")
    store = ran.app.deps.store
    with pytest.raises(RunNotFound):
        await store.load(ran.handle.run_id, tenant_id="other")
    assert await store.runs("other") == []


# --- Someone else changes the order --------------------------------------------


async def test_a_change_mid_run_is_decided_again(monkeypatch: pytest.MonkeyPatch) -> None:
    scenario = SCENARIOS["happy-path"]
    app: Foreman = app_for(scenario)
    runtime = native(app)
    reconcile = runtime.steps.reconcile

    async def then_amend(state: Any) -> None:
        await reconcile(state)
        app.mocks.erp.amend_line("PO-1001", "L1", quantity=60)

    monkeypatch.setattr(runtime.steps, "reconcile", then_amend)
    handle = await runtime.start(request_for(scenario))
    state = await runtime.state(handle.run_id)
    assert state.line_states["L1"].status is LineStatus.ESCALATED  # 100 confirmed, 60 now ordered
    assert "L1" not in {e["line"] for e in app.mocks.ledger.for_order("PO-1001")}
    assert state.line_states["L2"].status is LineStatus.CONFIRMED


# --- The command line ----------------------------------------------------------


@pytest.fixture
def _in_folder(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    monkeypatch.chdir(tmp_path)
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


@pytest.mark.usefixtures("_in_folder")
def test_cli_runs_a_scenario_and_shows_its_trace() -> None:
    result = CliRunner().invoke(cli, ["run", "--scenario", "price-variance", "--trace"])
    assert result.exit_code == 0, result.output
    assert "PRICE_TOL_003 v3" in result.output
    assert "escalate_to_buyer" in result.output
    run_id = result.output.strip().splitlines()[-1].split()[-1]
    shown = CliRunner().invoke(cli, ["trace", run_id[:12], "--http"])
    assert shown.exit_code == 0
    assert "erp" in shown.output


@pytest.mark.usefixtures("_in_folder")
def test_cli_explains_a_wrong_name() -> None:
    result = CliRunner().invoke(cli, ["run", "--scenario", "nope"])
    assert result.exit_code == 2
    assert "happy-path" in result.output
    assert CliRunner().invoke(cli, ["trace", "run_nope"]).exit_code == 1


# --- Figures and the page they came from ---------------------------------------------------------


@pytest.mark.parametrize(
    ("page", "believed"),
    [
        ("800 pcs at 0.25 each", True),
        ("800 pcs at £0.25 each", True),
        ("800 pcs, price 0,25.", True),
        ("800 pcs at 0.25? each", False),
        ("800 pcs at £0.25? each", False),
        ("800 pcs at 0.25\ufffd each", False),
        ("800 pcs at 0.2? each", False),
        ("800 pcs at 0.25? or 0.25 each", True),
    ],
)
def test_a_figure_that_cannot_be_read_is_not_believed(page: str, believed: bool) -> None:
    """A reader that is sure of itself is sure about a smudge as well."""
    line = ConfirmedLine(
        confirmed_quantity=800, unit_price=Decimal("0.25"), extraction_confidence=1
    )
    (checked,), missing = verify_against_document(page, [line])
    assert (checked.extraction_confidence == 1, missing == {}) == (believed, believed)


@pytest.mark.parametrize("read", ["0.2", "2"])
def test_what_is_left_of_a_smudged_figure_is_not_a_figure(read: str) -> None:
    line = ConfirmedLine(confirmed_quantity=800, unit_price=Decimal(read), extraction_confidence=1)
    (checked,), _ = verify_against_document("800 pcs at 0.2? each", [line])
    assert checked.extraction_confidence == 0.5
