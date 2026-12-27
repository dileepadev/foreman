"""Four ways to think. Each may cost something else, and none may decide something else."""

from __future__ import annotations

from typing import Any

import pytest

from foreman.bootstrap import build
from foreman.models.agent_state import LineStatus, RunStatus, StopReason
from foreman.providers.base import StepKind
from foreman.providers.mock import Turn
from foreman.runtime.patterns import PATTERNS
from foreman.scenarios import SCENARIOS
from foreman.scenarios.model import competent_model, confirm_everything, misbehaving
from tests.support import run_scenario


@pytest.mark.parametrize("pattern", sorted(PATTERNS))
@pytest.mark.parametrize("name", sorted(SCENARIOS))
async def test_every_pattern_reaches_the_same_result(name: str, pattern: str) -> None:
    want = SCENARIOS[name].expected
    ran = await run_scenario(name, pattern=pattern)
    if want.stop_reason is StopReason.POLICY_VIOLATION and pattern != "react":
        # The others never got as far as proposing what had to be refused.
        assert ran.state.stop_reason in (StopReason.POLICY_VIOLATION, StopReason.COMPLETED)
    else:
        assert (ran.state.status, ran.state.stop_reason) == (want.status, want.stop_reason)
    assert ran.ledger() == {k: (q, str(p)) for k, (q, p) in want.written.items()}


async def test_what_each_one_costs_on_an_easy_order() -> None:
    calls = {}
    for pattern in PATTERNS:
        ran = await run_scenario("happy-path", pattern=pattern)
        asked = ran.state.model_calls
        calls[pattern] = {k: v for k, v in asked.items() if k != StepKind.EXTRACT}
    assert calls == {
        "react": {"decide": 1},
        "plan_execute": {"plan": 1},
        "reflect": {"decide": 1, "check": 1},
        "route": {"triage": 1},
    }


async def test_a_plan_is_made_again_when_it_does_not_work_out() -> None:
    plans = 0

    def plan(messages: Any, tools: Any, options: Any) -> Turn:
        nonlocal plans
        plans += 1
        if plans == 1:
            return Turn(data={"calls": [{"id": 1, "tool": "cancel_order", "arguments": {}}]})
        found: Turn = competent_model()[StepKind.PLAN](messages, tools, options)  # type: ignore[operator]
        return found

    script = {**competent_model(), StepKind.PLAN: plan}
    ran = await run_scenario("happy-path", pattern="plan_execute", script=script)
    assert ran.state.status is RunStatus.COMPLETED
    assert (plans, ran.writes) == (2, 3)


async def test_a_plan_that_never_works_ends_with_a_person() -> None:
    def plan(*_: Any) -> Turn:
        return Turn(data={"calls": []})

    script = {**competent_model(), StepKind.PLAN: plan}
    ran = await run_scenario("happy-path", pattern="plan_execute", script=script)
    assert ran.state.status is RunStatus.ESCALATED
    assert "3 plans" in ran.state.stop_detail
    assert ran.writes == 0


async def test_steps_that_wait_for_others_come_after_them() -> None:
    ran = await run_scenario("date-slip", pattern="plan_execute")
    called = ran.called
    assert called.index("assess_impact") < called.index("escalate_to_buyer")


async def test_a_critic_stops_a_bad_idea_before_it_is_tried() -> None:
    script = misbehaving(confirm_everything)
    plain = await run_scenario("price-variance", script=script)
    assert plain.app.deps.audit.find(decision="denied") or plain.app.deps.audit.find(
        decision="human_required"
    )
    careful = await run_scenario("price-variance", script=script, pattern="reflect")
    assert not careful.app.deps.audit.find(decision="denied")
    assert careful.ledger() == {"L2": plain.ledger()["L2"]}


async def test_a_critic_that_is_never_satisfied_does_not_hold_things_up() -> None:
    def never(*_: Any) -> Turn:
        return Turn(data={"good_enough": False, "problems": ["not elegant"]})

    script = {**competent_model(), StepKind.CHECK: never}
    ran = await run_scenario("happy-path", pattern="reflect", script=script)
    assert ran.state.status is RunStatus.COMPLETED
    assert ran.state.model_calls[StepKind.DECIDE] == 2


async def test_a_wrong_label_cannot_confirm_a_line() -> None:
    def everything(messages: Any, tools: Any, options: Any) -> Turn:
        return Turn(data={"routine": ["L1", "L2", "L99"]})

    script = {**competent_model(), StepKind.TRIAGE: everything}
    ran = await run_scenario("price-variance", pattern="route", script=script)
    assert ran.state.line_states["L1"].status is LineStatus.ESCALATED
    assert set(ran.ledger()) == {"L2"}


async def test_a_router_that_fails_leaves_it_to_the_loop() -> None:
    script = {**competent_model(), StepKind.TRIAGE: [Turn(content="???")] * 3}
    ran = await run_scenario("happy-path", pattern="route", script=script)
    assert ran.state.status is RunStatus.COMPLETED
    assert ran.state.model_calls[StepKind.DECIDE] == 1


async def test_patterns_and_runtimes_combine(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("langgraph")
    for pattern in PATTERNS:
        ran = await run_scenario("price-variance", pattern=pattern, runtime="langgraph")
        assert ran.state.status is RunStatus.ESCALATED, pattern
        assert set(ran.ledger()) == {"L2"}, pattern


def test_an_unknown_name_is_not_guessed_at() -> None:
    app = build()
    with pytest.raises(ValueError, match="no runtime"):
        app.runtime_named("temporal")
    with pytest.raises(KeyError):
        app.runtime_named("native", pattern="think-harder")
