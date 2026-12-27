"""Runs and reviews: the everyday commands."""

from __future__ import annotations

import asyncio
from decimal import Decimal, InvalidOperation
from typing import Annotated, Literal

import typer

from foreman.agent.review_queue import AlreadyDecided
from foreman.commands.shared import TENANT, local, operator, since, stop
from foreman.core.errors import ForemanError
from foreman.models.agent_state import HumanDecision, LineOverride, RunStatus
from foreman.models.review import ReviewStatus
from foreman.report import render_review, render_run
from foreman.runtime.protocol import RunRequest

runs = typer.Typer(help="Runs: list them, look at one, resume or replay it.")
reviews = typer.Typer(help="Decisions that are waiting for a person.")

Since = Annotated[str | None, typer.Option(help="today, 90m, 24h, 7d or a date.")]


def _list_runs(since_: str | None, status: str) -> None:
    wanted = None if status in ("any", "interrupted") else status.upper()
    if wanted and wanted not in RunStatus:
        known = ", ".join(["any", "interrupted", *(s.lower() for s in RunStatus)])
        raise typer.BadParameter(f"status is one of {known}")

    async def go() -> None:
        found = await local().deps.store.runs(
            TENANT,
            since=since(since_),
            status=RunStatus(wanted) if wanted else None,
            interrupted=status == "interrupted",
        )
        if not found:
            typer.echo("No runs.")
        for run in found:
            state = "interrupted" if run.interrupted else run.status
            why = "" if run.stop_reason in (None, "COMPLETED") else f"  {run.stop_reason}"
            typer.echo(
                f"{run.run_id}  {run.started_at:%Y-%m-%d %H:%M}  {state:<11}"
                f"  {run.po_number:<9} {run.scenario or '—'}{why}"
            )

    asyncio.run(go())


@runs.callback(invoke_without_command=True)
def _runs(
    context: typer.Context,
    since: Since = None,
    status: Annotated[str, typer.Option(help="any, failed, escalated, interrupted, ...")] = "any",
) -> None:
    if context.invoked_subcommand is None:
        _list_runs(since, status)


@runs.command("list")
def list_runs(
    since: Since = None,
    status: Annotated[str, typer.Option(help="any, failed, escalated, interrupted, ...")] = "any",
) -> None:
    """Recent runs, newest first."""
    _list_runs(since, status)


@runs.command()
def show(run_id: str) -> None:
    """What one run decided."""

    async def go() -> None:
        try:
            state = await local().deps.store.load(run_id, tenant_id=TENANT)
        except ForemanError as exc:
            raise stop(str(exc)) from None
        typer.echo(render_run(state))

    asyncio.run(go())


@runs.command()
def resume(
    run_id: Annotated[str | None, typer.Argument(help="One run.")] = None,
    all_: Annotated[bool, typer.Option("--all", help="Every interrupted run.")] = False,
) -> None:
    """Carry on with runs whose process stopped. A write that landed is not repeated."""
    if bool(run_id) == all_:
        raise typer.BadParameter("give one run ID, or --all")

    async def go() -> None:
        app = local()
        ids = (
            [r.run_id for r in await app.deps.store.runs(TENANT, interrupted=True, limit=1000)]
            if run_id is None
            else [run_id]
        )
        if not ids:
            typer.echo("Nothing was interrupted.")
        for each in ids:
            try:
                handle = await app.runtime.recover(each)
            except ForemanError as exc:
                raise stop(f"{each}: {exc}") from None
            typer.echo(f"{each}  {handle.status}")

    asyncio.run(go())


@runs.command()
def replay(
    run_id: str,
    dry_run: Annotated[bool, typer.Option(help="Decide, and write nothing.")] = False,
) -> None:
    """Put a run's document through again. What has changed since then counts."""

    async def go() -> None:
        app = local()
        try:
            before = await app.deps.store.load(run_id, tenant_id=TENANT)
            runtime = app.shadow().runtime if dry_run else app.runtime
            handle = await runtime.start(
                RunRequest(
                    po_number=before.po_number,
                    confirmation_id=before.confirmation_id,
                    caller=operator(),
                    scenario=before.scenario,
                    limits=before.limits,
                )
            )
        except ForemanError as exc:
            raise stop(str(exc)) from None
        after = await runtime.state(handle.run_id)
        if dry_run:
            typer.echo("Nothing was written.\n")
        typer.echo(render_run(after))
        for line_id, line in after.line_states.items():
            was = before.line_states.get(line_id)
            if was and was.status is not line.status:
                typer.echo(f"\n  {line_id} was {was.status} and is now {line.status}")

    asyncio.run(go())


# --- Reviews ---------------------------------------------------------------------------


@reviews.callback(invoke_without_command=True)
def _reviews(
    context: typer.Context,
    stats: Annotated[bool, typer.Option(help="Only how many, and how old.")] = False,
) -> None:
    """Show what is waiting."""
    if context.invoked_subcommand is not None:
        return

    async def go() -> None:
        queue = local().deps.reviews
        if stats:
            found = await queue.stats(TENANT)
            typer.echo(f"open     {found.open}")
            typer.echo(f"overdue  {found.overdue}")
            typer.echo(f"oldest   {found.oldest_hours:.1f} hours")
            for status, n in sorted(found.by_status.items()):
                typer.echo(f"{status:<8} {n}")
            return
        items = await queue.items(TENANT, status=ReviewStatus.OPEN)
        typer.echo("\n\n".join(render_review(i) for i in items) or "Nothing is waiting.")

    asyncio.run(go())


@reviews.command()
def age() -> None:
    """Move late items up to a manager, and expire the ones nobody took."""

    async def go() -> None:
        app = local()
        changed = await app.deps.reviews.age()
        if app.notifier:
            await app.notifier.deliver_due()
        for item in changed:
            typer.echo(f"{item.review_id}  now {item.status}, for a {item.audience}")
        typer.echo(f"{len(changed)} items were late.")

    asyncio.run(go())


def _decide(
    review_id: str,
    verdict: Literal["approve", "reject", "modify"],
    role: str,
    note: str,
    needless: bool,
    terms: LineOverride | None = None,
) -> None:
    async def go() -> None:
        app = local()
        item = await app.deps.reviews.get(TENANT, review_id)
        if item is None:
            raise stop(f"no review {review_id}")
        decision = HumanDecision(
            reviewer=operator(role),
            verdict=verdict,
            line_ids=(item.line_id,),
            overrides={item.line_id: terms} if terms else {},
            note=note,
        )
        try:
            await app.decide(item.run_id, decision, needless=needless)
        except (ForemanError, AlreadyDecided) as exc:
            raise stop(str(exc)) from None
        if app.notifier:
            await app.notifier.deliver_due()
        typer.echo(render_run(await app.deps.store.load(item.run_id)))

    asyncio.run(go())


Role = Annotated[str, typer.Option(help="Decide as a buyer or a manager.")]
Note = Annotated[str, typer.Option(help="Why. Kept with the decision.")]
Needless = Annotated[bool, typer.Option(help="This did not need a person.")]


@reviews.command()
def approve(
    review_id: str, role: Role = "buyer", note: Note = "", needless: Needless = False
) -> None:
    """Confirm the line at the supplier's terms."""
    _decide(review_id, "approve", role, note, needless)


@reviews.command()
def reject(
    review_id: str, role: Role = "buyer", note: Note = "", needless: Needless = False
) -> None:
    """Do not confirm the line."""
    _decide(review_id, "reject", role, note, needless)


@reviews.command()
def modify(
    review_id: str,
    quantity: Annotated[int, typer.Option(help="Units agreed.")],
    price: Annotated[str, typer.Option(help="Unit price agreed.")],
    role: Role = "buyer",
    note: Note = "",
    needless: Needless = False,
) -> None:
    """Confirm the line at terms of your own."""
    try:
        terms = LineOverride(quantity=quantity, unit_price=Decimal(price))
    except (InvalidOperation, ValueError):
        raise typer.BadParameter("quantity and price must be positive numbers") from None
    _decide(review_id, "modify", role, note, needless, terms)
