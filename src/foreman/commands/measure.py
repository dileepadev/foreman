"""How well it is doing: the golden suite, the metrics, and the checks on both."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any

import typer

from foreman.bootstrap import Foreman, build
from foreman.commands.shared import TENANT, local, named, operator, since, stop, warehouse
from foreman.core.config import get_settings
from foreman.core.errors import ForemanError
from foreman.eval import drift as drifting
from foreman.eval import judge as judging
from foreman.eval import shadow as shadowing
from foreman.eval.suite import record as record_golden
from foreman.eval.suite import render_suite, run_suite
from foreman.governance.audit import ChainBroken
from foreman.models.labels import Label, LabelSource
from foreman.obs import metrics as numbers
from foreman.obs.labels import sampled
from foreman.providers.mock import MockProvider
from foreman.runtime.authority import rule_descriptions
from foreman.scenarios import Scenario

judge = typer.Typer(help="Grade runs with a model, and check the grader against a person.")
audit = typer.Typer(help="Check finished runs by hand, and check the audit log itself.")

Since = Annotated[str | None, typer.Option(help="today, 90m, 24h, 7d or a date.")]


def _live(scenario: Scenario) -> Foreman:
    """A scenario's world in memory, and whoever the settings say answers."""
    script = MockProvider(scenario.script())
    return build(world=scenario.world(), model=script, models=get_settings())


def eval_(
    scenario: Annotated[list[str] | None, typer.Option(help="Only these.")] = None,
    record: Annotated[bool, typer.Option(help="Keep these runs as the recorded ones.")] = False,
    report: Annotated[Path | None, typer.Option(help="Also write the report here.")] = None,
    live: Annotated[
        bool, typer.Option(help="Ask the models in the settings, and not the script.")
    ] = False,
) -> None:
    """Run the golden suite. Fails when a property does not hold or a run got much dearer."""
    if live and record:
        raise typer.BadParameter("only scripted runs are kept, because they never vary")
    names = [named(n).name for n in scenario] if scenario else None

    async def go() -> None:
        found = await (run_suite(names, make=_live) if live else run_suite(names))
        text = render_suite(found)
        typer.echo(text)
        if report:
            report.write_text(text + "\n", encoding="utf-8")
        if record:
            kept = record_golden(found)
            typer.echo(f"\nRecorded {len(kept)} trajectories. Read the diff before you keep it.")
        # A real model spends what it spends. Only what it did is held against it.
        elif not (all(r.passed for r in found.results) if live else found.passed):
            raise typer.Exit(1)

    asyncio.run(go())


def canary() -> None:
    """Ask the model fixed questions, to notice when it is no longer the same model."""

    async def go() -> None:
        app = local()
        history = drifting.CanaryHistory(app.database)
        well = True
        for model in drifting.each_model(app.deps.model):
            try:
                report = await history.note(await drifting.run_canaries(model))
            except ForemanError as exc:
                typer.echo(f"{model.name}: could not be asked: {exc}")
                well = False
                continue
            typer.echo(f"{report.provider}: asked for {report.model}, served by {report.served_by}")
            for name in report.passed:
                typer.echo(f"  pass  {name}")
            for name, said in report.failed.items():
                typer.echo(f"  FAIL  {name}: {said!r}")
            if report.changed_since:
                typer.echo(f"The answers changed since {report.changed_since:%Y-%m-%d %H:%M} UTC.")
            well = well and report.ok
        if not well:
            raise typer.Exit(1)

    asyncio.run(go())


def shadow(
    history: Annotated[Path | None, typer.Option(help="The team's decisions, as TOML.")] = None,
) -> None:
    """Decide past documents again, write nothing, and compare with what the team did."""

    async def go() -> None:
        actions = shadowing.load_history(history) if history else shadowing.load_history()
        report, _ = await shadowing.shadow(local(), actions, operator())
        typer.echo(report.render())
        if not report.may_deploy:
            raise typer.Exit(1)

    asyncio.run(go())


def _baseline() -> Path:
    return Path(get_settings().warehouse_dir) / "baseline.json"


def metrics(
    since: Since = None,
    compare: Annotated[
        str | None, typer.Option(help="`baseline`, or `previous` for the time before that.")
    ] = None,
    save_baseline: Annotated[bool, typer.Option(help="Keep these to compare with.")] = False,
) -> None:
    """Outcome, behaviour, cost and speed."""
    start = _when(since)

    async def go() -> None:
        store = await warehouse(local())
        now = numbers.measure(store, tenant_id=TENANT, since=start)
        before = None
        if compare == "baseline":
            if not _baseline().exists():
                raise stop("There is no baseline yet: foreman metrics --save-baseline")
            before = numbers.Kpis.model_validate_json(_baseline().read_text(encoding="utf-8"))
        elif compare == "previous":
            if start is None:
                raise typer.BadParameter("--compare previous needs --since")
            length = datetime.now(UTC) - start
            before = numbers.measure(store, tenant_id=TENANT, since=start - length, until=start)
        elif compare is not None:
            raise typer.BadParameter("compare with `baseline` or `previous`")
        typer.echo(numbers.render_kpis(now, before))
        for alert in numbers.alerts(now, before):
            typer.echo(f"\n{alert.severity.upper()}  {alert.name}: {alert.detail}")
        if save_baseline:
            _baseline().write_text(now.model_dump_json(indent=2), encoding="utf-8")
            typer.echo(f"\nSaved to {_baseline()}")

    _run(go)


def cost(
    since: Since = None,
    group_by: Annotated[str, typer.Option(help="scenario, tenant, model, day")] = "scenario",
) -> None:
    """What it cost, dearest first."""
    groups = tuple(g.strip() for g in group_by.split(",") if g.strip())

    async def go() -> None:
        store = await warehouse(local())
        try:
            rows = numbers.cost_by(store, groups, since=_when(since))
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from None
        for row in rows:
            name = "  ".join(f"{row[g]!s:<22}" for g in groups)
            typer.echo(
                f"{name}{row['runs']:>5} runs  {row['cost_cents'] or 0:>10.4f}c"
                f"  {row['per_run'] or 0:.4f}c a run"
                f"  {row['input_tokens'] or 0:>8} in {row['output_tokens'] or 0:>7} out"
            )

    _run(go)


def rules(since: Since = None) -> None:
    """Which rules decide lines, and which never have."""
    known = rule_descriptions()

    async def go() -> None:
        store = await warehouse(local())
        start = _when(since)
        where = "WHERE day >= CAST(? AS DATE)" if start else ""
        for row in store.query(
            f"SELECT rule, sum(lines)::BIGINT AS lines FROM gold_rules {where}"
            " GROUP BY rule ORDER BY lines DESC, rule",
            [start] if start else [],
        ):
            typer.echo(f"{row['lines']:>6}  {row['rule']}")
        for rule, text in numbers.unfired_rules(store, known).items():
            typer.echo(f" never  {rule}: {text}")

    _run(go)


def drift(
    split: Annotated[str, typer.Option(help="Where the recent part starts.")] = "2d",
    since: Annotated[str, typer.Option(help="Where the earlier part starts.")] = "30d",
) -> None:
    """Whether inputs, outcomes or cost have moved."""

    async def go() -> None:
        store = await warehouse(local())
        middle, start = _when(split), _when(since)
        assert middle is not None
        assert start is not None
        found = drifting.drift(store, split=middle, since=start, tenant_id=TENANT)
        typer.echo(f"{found.before_runs} runs before, {found.after_runs} after\n")
        for shift in found.shifts:
            value = "" if shift.value is None else f"{shift.measure} {shift.value}"
            typer.echo(f"  {shift.what:<20}{shift.verdict:<18}{value}")

    _run(go)


# --- The judge ----------------------------------------------------------------------------


@judge.command("score")
def score(run_id: str) -> None:
    """Grade one run."""

    async def go() -> None:
        app = local()
        state = await app.deps.store.load(run_id, tenant_id=TENANT)
        card = await judging.Judge(app.deps.model).score(state)
        for name in judging.CRITERIA:
            given = getattr(card, name)
            typer.echo(f"  {name:<16}{given.score}  {given.evidence}")
        typer.echo("\nAdvisory. A judge counts only after `foreman judge calibrate`.")

    _run(go)


@judge.command("sheet")
def sheet(
    path: Path, runs: Annotated[int, typer.Option(help="How many.")] = judging.CALIBRATION_RUNS
) -> None:
    """Write a spreadsheet of runs for a person to grade from 1 to 5."""

    async def go() -> None:
        app = local()
        found = await app.deps.store.runs(TENANT, limit=runs)
        states = [await app.deps.store.load(r.run_id) for r in found if r.status != "RUNNING"]
        count = judging.write_sheet(path, states)
        typer.echo(f"{count} runs in {path}.")
        if count < judging.CALIBRATION_RUNS:
            typer.echo(f"A judge may gate only after {judging.CALIBRATION_RUNS}.")

    _run(go)


@judge.command("calibrate")
def calibrate(path: Path) -> None:
    """Grade the same runs and report how far the judge and the person agree."""

    async def go() -> None:
        app = local()
        person = judging.read_sheet(path)
        if not person:
            raise stop(f"{path} has no row with every score filled in")
        grader = judging.Judge(app.deps.model)
        cards = {
            run_id: await grader.score(await app.deps.store.load(run_id, tenant_id=TENANT))
            for run_id in person
        }
        found = judging.calibrate(person, {k: c.scores() for k, c in cards.items()})
        typer.echo(f"{found.runs} runs graded by both, judge {app.deps.model.model_id}\n")
        for name in judging.CRITERIA:
            standing = "may gate" if found.may_gate(name) else "advisory"
            flat = ", one score throughout" if name in found.flat else ""
            typer.echo(
                f"  {name:<16}kappa {found.kappa[name]:+.2f}"
                f"  weighted {found.weighted[name]:+.2f}  {standing}{flat}"
            )
        typer.echo("\nHow often the judge gave each score:")
        for name, counts in judging.spread(cards.values()).items():
            typer.echo(f"  {name:<16}" + "  ".join(f"{s}: {n}" for s, n in counts.items()))

    _run(go)


# --- Audits ----------------------------------------------------------------------------------


@audit.command("verify")
def verify() -> None:
    """Check that no entry of the audit log was changed or removed."""
    try:
        typer.echo(f"{local().deps.audit.verify()} entries, unbroken.")
    except ChainBroken as exc:
        raise stop(f"The audit log has been changed: {exc}") from None


@audit.command("next")
def next_(
    rate: Annotated[float, typer.Option(min=0, max=1, help="Share of runs to check.")] = 0.05,
) -> None:
    """The next finished run to check by hand. The agent's decision is not shown."""

    async def go() -> None:
        app = local()
        done = await app.deps.store.runs(TENANT, limit=10_000)
        finished = [r.run_id for r in done if r.status == "COMPLETED" and sampled(r.run_id, rate)]
        waiting = await app.labels.unlabelled(TENANT, finished)
        if not waiting:
            typer.echo(f"Nothing left to check. {len(finished)} runs were in the sample.")
            return
        state = await app.deps.store.load(waiting[-1], tenant_id=TENANT)
        document = await app.deps.intake.document(state.confirmation_id)
        typer.echo(f"{state.run_id}   {len(waiting)} waiting\n")
        for line in state.purchase_order.lines if state.purchase_order else ():
            typer.echo(
                f"  {line.line_id}  {line.sku}  {line.quantity} @ {line.unit_price}"
                f"  due {line.promised_date}"
            )
        typer.echo(f"\n{document.text}\n")
        typer.echo("For each line, say what should have happened:")
        typer.echo(f"  foreman audit answer {state.run_id} LINE --confirm | --person")

    _run(go)


@audit.command("answer")
def answer(
    run_id: str,
    line_id: str,
    confirm: Annotated[
        bool, typer.Option("--confirm/--person", help="Confirm it, or send it to a person?")
    ],
    quantity: Annotated[int | None, typer.Option(help="If confirmed: units.")] = None,
    price: Annotated[str | None, typer.Option(help="If confirmed: unit price.")] = None,
    note: str = "",
) -> None:
    """Record what should have happened to a line. A silent error is found here or not at all."""

    async def go() -> None:
        app = local()
        state = await app.deps.store.load(run_id, tenant_id=TENANT)
        line = state.line_states.get(line_id)
        if line is None:
            raise stop(f"{run_id} has no line {line_id}")
        right = confirm
        if line.status.is_written and quantity is not None:
            right = right and quantity == line.confirmed_quantity
        if line.status.is_written and price is not None:
            right = right and Decimal(price) == line.confirmed_price
        await app.labels.add(
            [
                Label(
                    tenant_id=TENANT,
                    run_id=run_id,
                    line_id=line_id,
                    source=LabelSource.AUDIT,
                    needs_human=not confirm,
                    correct=right if line.status.is_written else None,
                    by=operator().principal_id,
                    note=note,
                    at=datetime.now(UTC),
                )
            ]
        )
        if line.status.is_written and not right:
            typer.echo(
                "SILENT ERROR. The line was confirmed and should not have been, or not at those "
                "terms.\nTreat it as severity 1: foreman writes disable, then docs/runbook.md 4.1."
            )
            raise typer.Exit(2)
        typer.echo("Recorded.")

    _run(go)


def _when(text: str | None) -> datetime | None:
    return since(text)


def _run(go: Callable[[], Coroutine[Any, Any, None]]) -> None:
    try:
        asyncio.run(go())
    except ForemanError as exc:
        raise stop(str(exc)) from None
