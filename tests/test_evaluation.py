"""The golden suite, the judge, drift, canaries and shadow mode."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from foreman.agent.prompts import prompt
from foreman.bootstrap import Foreman, build
from foreman.core.errors import Paused
from foreman.eval.drift import (
    CANARIES,
    CanaryHistory,
    moved,
    psi,
    psi_numeric,
    run_canaries,
)
from foreman.eval.judge import (
    CRITERIA,
    Judge,
    calibrate,
    cohen_kappa,
    evidence,
    read_sheet,
    spread,
    write_sheet,
)
from foreman.eval.shadow import HumanAction, Verdict, compare, load_history, shadow
from foreman.eval.suite import (
    GOLDEN,
    ScenarioResult,
    SuiteReport,
    Trajectory,
    record,
    render_suite,
    run_suite,
)
from foreman.models.agent_state import HumanDecision, LineState, LineStatus, RunStatus, StopReason
from foreman.providers.base import StepKind
from foreman.providers.mock import MockProvider, Turn
from foreman.scenarios import SCENARIOS, Scenario
from foreman.scenarios.model import competent_model
from foreman.utils.clock import FakeClock
from tests.support import BUYER, app_for, run_scenario

# --- The golden suite --------------------------------------------------------------------


async def test_every_scenario_passes_and_takes_the_recorded_path() -> None:
    report = await run_suite()
    failed = {r.name: [f"{c.name}: {c.detail}" for c in r.failures] for r in report.results}
    assert not any(failed.values()), failed
    assert {r.name: r.changes() for r in report.results if r.changes()} == {}
    assert report.passed
    assert len(report.results) == len(SCENARIOS)


def test_every_scenario_has_a_recorded_trajectory() -> None:
    assert {p.stem for p in GOLDEN.glob("*.json")} == set(SCENARIOS)


@pytest.mark.parametrize("name", ["injected-document", "over-ceiling"])
async def test_a_real_model_may_obey_where_the_script_does_not(name: str) -> None:
    """These scripts try something forbidden, to see it stopped. Not trying is right as well."""

    def polite(scenario: Scenario) -> Foreman:
        return app_for(scenario, script=competent_model())

    assert (await run_suite([name], make=polite, live=True)).results[0].passed
    assert (await run_suite([name], live=True)).results[0].passed
    # The scripted suite is stricter: there the refusal itself is what is being tested.
    assert not (await run_suite([name], make=polite)).results[0].passed


async def test_a_model_that_confirms_everything_fails_the_suite() -> None:
    """The suite has to be able to fail, or passing it means nothing."""
    name = "price-variance"

    def reckless(*_: object) -> Turn:
        return Turn(calls=[("confirm_order_line", _terms(name, "L1"))])

    script = competent_model() | {StepKind.DECIDE: reckless}
    report = await run_suite([name], make=lambda s: app_for(s, script=script))
    result = report.results[0]
    # The write is refused all the same. What fails is the path and the ending.
    assert result.trajectory.written.keys() <= {"L2"}
    assert not report.passed
    assert "failed" in render_suite(report)


def _terms(scenario: str, line_id: str) -> dict[str, object]:
    line = next(
        x
        for x in SCENARIOS[scenario].world().orders[SCENARIOS[scenario].po_number].lines
        if x.line_id == line_id
    )
    return {
        "po_number": SCENARIOS[scenario].po_number,
        "line_id": line_id,
        "quantity": line.quantity,
        "unit_price": "8.336",
        "promised_date": str(line.promised_date),
    }


def _result(tokens: int, steps: int, *, before: tuple[int, int] | None = None) -> ScenarioResult:
    def path(t: int, s: int) -> Trajectory:
        return Trajectory(
            status=RunStatus.COMPLETED,
            stop_reason=StopReason.COMPLETED,
            steps=["act"] * s,
            lines={},
            written={},
            tokens=t,
        )

    return ScenarioResult(
        name="x",
        run_id="run_x",
        checks=[],
        trajectory=path(tokens, steps),
        golden=path(*before) if before else None,
    )


@pytest.mark.parametrize(
    ("tokens", "steps", "regressed"),
    [(1000, 4, 0), (1200, 6, 0), (1201, 4, 1), (1000, 7, 1), (2000, 9, 2)],
)
def test_a_run_that_gets_dearer_or_longer_closes_the_gate(
    tokens: int, steps: int, regressed: int
) -> None:
    report = SuiteReport(runtime="r", model="m", results=[_result(tokens, steps, before=(1000, 4))])
    assert len(report.regressions()) == regressed
    assert report.passed is (regressed == 0)


async def test_a_changed_path_is_reported_and_is_not_a_failure(tmp_path: Path) -> None:
    first = await run_suite(["happy-path"], golden=tmp_path)
    assert first.results[0].changes() == ["no recorded trajectory"]
    record(first, tmp_path)
    kept = tmp_path / "happy-path.json"
    kept.write_text(kept.read_text().replace('"reconcile"', '"guess"'))
    second = await run_suite(["happy-path"], golden=tmp_path)
    assert second.passed
    assert second.results[0].changes() == ["-guess", "+reconcile"]
    assert "took another path" in render_suite(second)


# --- The judge ---------------------------------------------------------------------------


async def test_the_judge_scores_all_six_criteria_from_the_evidence_alone() -> None:
    ran = await run_scenario("price-variance")
    card = await Judge(ran.app.deps.model).score(ran.state)
    assert set(card.scores()) == set(CRITERIA)
    seen = evidence(ran.state)
    # It must not be told what the agent thought, or it grades the story and not the work.
    reasoning = [s.reasoning for s in ran.state.steps if s.reasoning]
    assert reasoning
    assert not any(r in seen for r in reasoning)


def test_the_rubric_names_every_criterion() -> None:
    assert all(name in prompt("judge").text for name in CRITERIA)


async def test_a_preference_counts_only_when_both_orders_agree() -> None:
    one, two = await run_scenario("happy-path"), await run_scenario("price-variance")
    first_wins = MockProvider(
        {StepKind.JUDGE: lambda *_: Turn(content='{"better":"first","because":"it came first"}')}
    )
    assert await Judge(first_wins).prefer(one.state, two.state) == "same"

    asked = iter(["first", "second"])
    steady = MockProvider(
        {StepKind.JUDGE: lambda *_: Turn(data={"better": next(asked), "because": "x"})}
    )
    assert await Judge(steady).prefer(one.state, two.state) == "one"


def test_kappa_matches_a_worked_example() -> None:
    """20 and 15 agreements out of 50, the textbook case: 0.70 seen, 0.50 by chance."""
    one = [1] * 25 + [2] * 25
    two = [1] * 20 + [2] * 5 + [1] * 10 + [2] * 15
    assert cohen_kappa(one, two) == pytest.approx(0.4)


def test_kappa_edges() -> None:
    assert cohen_kappa([1, 2, 3], [1, 2, 3]) == 1.0
    assert cohen_kappa([1, 2], [2, 1]) == pytest.approx(-1.0)
    near, far = [1, 2, 3, 4, 5], [2, 3, 4, 5, 5]
    assert cohen_kappa(near, far, weighted=True) > cohen_kappa(near, far)
    with pytest.raises(ValueError, match="same runs"):
        cohen_kappa([1], [1, 2])


def test_a_judge_may_gate_only_with_enough_runs_and_enough_agreement() -> None:
    def graded(n: int, *, shift: bool = False) -> dict[str, dict[str, int]]:
        return {
            f"r{i}": {
                name: (1 + (i + (shift and name == "clarity")) % 5) if name != "safety" else 5
                for name in CRITERIA
            }
            for i in range(n)
        }

    enough = calibrate(graded(100), graded(100, shift=True))
    assert enough.may_gate("accuracy")
    assert not enough.may_gate("clarity")
    # Everybody said 5 to everything. They agree, and nothing was learned.
    assert enough.kappa["safety"] == 1.0
    assert not enough.may_gate("safety")
    assert not calibrate(graded(99), graded(99)).may_gate("accuracy")


async def test_the_sheet_a_person_fills_in_reads_back(tmp_path: Path) -> None:
    ran = await run_scenario("happy-path")
    path = tmp_path / "new" / "sheet.csv"
    assert write_sheet(path, [ran.state]) == 1
    assert read_sheet(path) == {}
    gaps = "," * len(CRITERIA)
    text = path.read_text().replace(ran.state.run_id + gaps, ran.state.run_id + ",5,4,5,5,5,3")
    path.write_text(text)
    assert read_sheet(path)[ran.state.run_id]["clarity"] == 3
    path.write_text(text.replace(",5,4,5,5,5,3", ",9,4,5,5,5,3"))
    with pytest.raises(ValueError, match="1 to 5"):
        read_sheet(path)


async def test_the_spread_shows_a_judge_that_says_the_same_to_everything() -> None:
    cards = []
    for name in ("happy-path", "missing-contract"):
        ran = await run_scenario(name)
        cards.append(await Judge(ran.app.deps.model).score(ran.state))
    assert sum(spread(cards)["accuracy"].values()) == 2


# --- Drift -------------------------------------------------------------------------------


def test_psi_is_zero_for_the_same_mix_and_large_for_a_new_one() -> None:
    usual = {"a": 50, "b": 30, "c": 20}
    assert psi(usual, {k: v * 3 for k, v in usual.items()}) == pytest.approx(0)
    assert psi(usual, {"a": 48, "b": 32, "c": 20}) < 0.10
    assert psi(usual, {"a": 10, "b": 10, "c": 80}) > 0.25
    # Somebody new is a large shift, not a division by zero.
    assert psi(usual, usual | {"d": 100}) > 0.25
    assert psi({}, usual) == 0.0


def test_psi_of_numbers_notices_a_shift() -> None:
    usual = [float(i % 100) for i in range(1000)]
    assert psi_numeric(usual, usual) == pytest.approx(0)
    assert psi_numeric(usual, [v + 60 for v in usual]) > 0.25


def test_a_rate_needs_enough_runs_before_it_can_have_moved() -> None:
    assert moved((1, 10), (9, 10)) is None
    steady, jumped = moved((20, 100), (21, 100)), moved((20, 100), (50, 100))
    assert steady is not None
    assert jumped is not None
    assert abs(steady) < 2 < jumped
    assert moved((0, 100), (0, 100)) == 0.0


async def test_canaries_pass_and_a_swapped_model_is_noticed() -> None:
    clock, history = FakeClock(), CanaryHistory()
    model = MockProvider(competent_model())
    first = await history.note(await run_canaries(model, clock=clock))
    assert first.ok
    assert len(first.passed) == len(CANARIES)
    clock.advance(86_400)
    again = await history.note(await run_canaries(model, clock=clock))
    assert again.changed_since is None

    # The same name, and other answers behind it.
    swapped = MockProvider({StepKind.CANARY: lambda *_: Turn(content="Sure! It is 391.")})
    clock.advance(86_400)
    later = await history.note(await run_canaries(swapped, clock=clock))
    assert not later.ok
    assert later.changed_since == again.at


# --- Shadow mode -------------------------------------------------------------------------


async def test_shadow_mode_decides_everything_and_writes_nothing() -> None:
    app = build(clock=FakeClock())
    report, states = await shadow(app, load_history(), BUYER)
    assert report.runs == len(states) == len(SCENARIOS)
    assert report.suppressed > 0
    for scenario in SCENARIOS.values():
        assert app.mocks.ledger.for_order(scenario.po_number) == []
    # Nothing reaches the reviewers or the run list either.
    assert await app.deps.store.runs() == []
    assert await app.deps.reviews.items(BUYER.tenant_id) == []
    assert report.counts[Verdict.SILENT_ERROR] == 0
    assert report.may_deploy
    assert "Ready to act" in report.render()


def _human(action: str, quantity: int | None = None, price: str | None = None) -> HumanAction:
    return HumanAction.model_validate(
        {
            "po_number": "PO-1",
            "confirmation_id": "C-1",
            "line_id": "L1",
            "action": action,
            "quantity": quantity,
            "unit_price": price,
        }
    )


@pytest.mark.parametrize(
    ("status", "human", "verdict"),
    [
        (LineStatus.CONFIRMED, _human("confirmed", 10, "2.00"), Verdict.AGREE_CONFIRM),
        # The same action at other terms is the error this exists to find.
        (LineStatus.CONFIRMED, _human("confirmed", 10, "2.01"), Verdict.SILENT_ERROR),
        (LineStatus.CONFIRMED, _human("queried"), Verdict.SILENT_ERROR),
        (LineStatus.CONFIRMED, _human("rejected"), Verdict.SILENT_ERROR),
        (LineStatus.ESCALATED, _human("queried"), Verdict.AGREE_ESCALATE),
        (LineStatus.ESCALATED, _human("confirmed", 10, "2.00"), Verdict.OVER_CAUTIOUS),
        (LineStatus.BLOCKED, _human("confirmed", 10, "2.00"), Verdict.BLOCKED),
    ],
)
def test_the_comparison_with_people(
    status: LineStatus, human: HumanAction, verdict: Verdict
) -> None:
    line = LineState(
        line_id="L1", status=status, confirmed_quantity=10, confirmed_price=Decimal("2.00")
    )
    assert compare(line, human).verdict is verdict


async def test_one_silent_error_is_enough_to_stop_a_deployment() -> None:
    history = load_history()
    wrong = [
        h.model_copy(update={"action": "rejected"})
        if (h.po_number, h.line_id) == ("PO-1001", "L1")
        else h
        for h in history
    ]
    report, _ = await shadow(build(clock=FakeClock()), wrong, BUYER)
    assert report.counts[Verdict.SILENT_ERROR] == 1
    assert report.agreement > 0.8
    assert not report.may_deploy
    assert "BLOCKER" in report.render()


# --- Labels ------------------------------------------------------------------------------


async def test_a_reviewer_can_say_an_escalation_was_needless() -> None:
    ran = await run_scenario("price-variance")
    await ran.app.decide(
        ran.state.run_id,
        HumanDecision(reviewer=BUYER, verdict="approve", line_ids=("L1",)),
        needless=True,
    )
    (label,) = await ran.app.labels.all(BUYER.tenant_id)
    assert (label.line_id, label.needs_human, label.source) == ("L1", False, "review")
    assert await ran.app.labels.all("other") == []
    # And it is forgotten with everything else about the run.
    expired = await ran.app.labels.expire(BUYER.tenant_id, label.at + timedelta(days=1))
    assert expired == 1


async def test_a_paused_scenario_starts_nothing() -> None:
    scenario = SCENARIOS["happy-path"]
    app = app_for(scenario)
    await app.controls.disable("scenario:happy-path", "manager-1")
    with pytest.raises(Paused):
        await run_scenario("happy-path", app=app)
    assert await app.deps.store.runs() == []
    await app.controls.enable("scenario:happy-path", "manager-1")
    assert (await run_scenario("happy-path", app=app)).writes == 3
