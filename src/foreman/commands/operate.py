"""Keeping it running: switches, health, rebuilding, and forgetting."""

from __future__ import annotations

import asyncio
from typing import Annotated

import typer

from foreman.commands.shared import TENANT, local, named, operator, since, stop, warehouse
from foreman.core.config import get_settings
from foreman.governance.controls import HOSTED, WRITES
from foreman.providers.base import ModelTier
from foreman.providers.cost import Spending, price_table
from foreman.providers.registry import chosen

tools = typer.Typer(help="Switch single tools off and on.")
writes = typer.Typer(help="Put every run in read-only mode. Work is escalated, not lost.")
hosted = typer.Typer(help="Hosted models. Off keeps every call on this machine.")
scenario = typer.Typer(help="Stop a workflow from accepting new runs.")
index = typer.Typer(help="The document index.")
graph = typer.Typer(help="The supply graph.")
store = typer.Typer(help="The analytics warehouse.")


def _switch(name: str, on: bool) -> None:
    async def go() -> None:
        controls = local().controls
        by = operator("manager").principal_id
        await (controls.enable if on else controls.disable)(name, by)
        typer.echo(f"{name} is {'on' if on else 'off'}.")

    asyncio.run(go())


def switches() -> None:
    """What has been switched off, by whom and when."""

    async def go() -> None:
        off = await local().controls.off()
        for switch in off:
            at = f"{switch.changed_at:%Y-%m-%d %H:%M} UTC"
            typer.echo(f"{switch.name} is off since {at}, by {switch.changed_by}")
        if not off:
            typer.echo("Everything is on.")

    asyncio.run(go())


def _tool(name: str) -> str:
    known = local().registry.write_tools
    if name not in known:
        raise typer.BadParameter(f"only tools that change something: {', '.join(known)}")
    return f"tool:{name}"


@tools.command("disable")
def tools_disable(name: str) -> None:
    """Make one action unavailable."""
    _switch(_tool(name), on=False)


@tools.command("enable")
def tools_enable(name: str) -> None:
    """Make it available again."""
    _switch(_tool(name), on=True)


@writes.command("disable")
def writes_disable() -> None:
    """Stop every write to the ERP. The first thing to do when one may be wrong."""
    _switch(WRITES, on=False)


@writes.command("enable")
def writes_enable() -> None:
    """Allow writes again."""
    _switch(WRITES, on=True)


@scenario.command("pause")
def scenario_pause(name: str) -> None:
    """Refuse new runs of one workflow."""
    _switch(f"scenario:{named(name).name}", on=False)


@scenario.command("resume")
def scenario_resume(name: str) -> None:
    """Accept them again."""
    _switch(f"scenario:{named(name).name}", on=True)


def health(
    connector: Annotated[str | None, typer.Option(help="erp, crm, portal or logistics")] = None,
) -> None:
    """Whether each connected system answers."""

    async def go() -> None:
        found = [c for c in local().systems.all() if connector in (None, c.name)]
        if not found:
            raise typer.BadParameter(f"no connector {connector!r}")
        states = await asyncio.gather(*(c.health() for c in found))
        for state in states:
            detail = f"  {state.detail}" if state.detail else ""
            up = "ok" if state.healthy else "DOWN"
            typer.echo(f"{state.connector:<10} {up:<5} breaker {state.breaker}{detail}")
        if not all(s.healthy for s in states):
            raise typer.Exit(1)

    asyncio.run(go())


@index.command("rebuild")
def index_rebuild() -> None:
    """Index every document again."""

    async def go() -> None:
        report = await local().library.refresh(TENANT, rebuild=True)
        typer.echo(f"{len(report.updated) + len(report.added)} documents indexed.")
        for uri, why in report.refused.items():
            typer.echo(f"  refused {uri}: {why}")
        for doc_id, flags in report.flagged.items():
            typer.echo(f"  {doc_id} looks like an attack: {', '.join(flags)}")

    asyncio.run(go())


@graph.command("rebuild")
def graph_rebuild() -> None:
    """Build the graph again from the connected systems."""

    async def go() -> None:
        app = local()
        await app.library.ready(TENANT)
        typer.echo(f"{await app.graph.rebuild(TENANT)} edges.")
        for group in await app.graph.communities(TENANT):
            typer.echo(f"  {group.summary}")

    asyncio.run(go())


@store.command("rebuild")
def warehouse_rebuild() -> None:
    """Work out the reporting tables again from the raw spans."""

    async def go() -> None:
        found = await warehouse(local())
        for name, rows in found.rebuild().items():
            typer.echo(f"{rows:>7}  {name}")

    asyncio.run(go())


def ask(question: str, role: Annotated[str, typer.Option(help="Who is asking.")] = "buyer") -> None:
    """Ask the contracts something. The answer cites them, or says they do not say."""

    async def go() -> None:
        answer = await local().answer(operator(role), question)
        typer.echo(answer.text)
        for statement in answer.unsupported:
            typer.echo(f"  left out: {statement.text} ({statement.problem})")
        for clash in answer.conflicts:
            typer.echo(
                f"  they disagree: {clash.earlier} ({clash.earlier_date}) says"
                f" {', '.join(clash.only_earlier)}, {clash.later} ({clash.later_date}) says"
                f" {', '.join(clash.only_later)}"
            )

    asyncio.run(go())


def erase(
    entity: Annotated[str, typer.Argument(help="An ID, a name or an address.")],
    yes: Annotated[bool, typer.Option("--yes", help="Do it. This cannot be undone.")] = False,
) -> None:
    """Forget everything that mentions something, in every store, and then look again."""
    if not yes:
        raise stop(
            f"This removes every run, review and document that mentions {entity}. Add --yes."
        )

    async def go() -> None:
        by = operator("manager").principal_id
        report = await local().forget(TENANT, entity, by=by)
        for name, count in report.removed.items():
            typer.echo(f"{count:>5}  {name}")
        if not report.complete:
            raise stop(f"Still mentioned in: {', '.join(report.remaining)}")
        typer.echo(
            "Nothing mentions it now. Two things stay by design: the audit log, and the key of"
            " each write with its order number, so that no line is ever written twice."
        )

    asyncio.run(go())


def expire(
    older_than: Annotated[str, typer.Option("--older-than", help="90d, 24h or a date.")],
    yes: Annotated[bool, typer.Option("--yes", help="Do it. This cannot be undone.")] = False,
) -> None:
    """Delete runs, traces and history past an age. What waits for a person is kept."""
    before = since(older_than)
    if before is None:
        raise typer.BadParameter("give an age or a date")
    if not yes:
        raise stop(
            f"This deletes finished work from before {before:%Y-%m-%d %H:%M} UTC. Add --yes."
        )

    async def go() -> None:
        removed = await local().expire(TENANT, before, by=operator("manager").principal_id)
        for name, count in removed.items():
            typer.echo(f"{count:>5}  {name}")

    asyncio.run(go())


@hosted.command("disable")
def hosted_disable() -> None:
    """Send nothing to a hosted model. Runs go on with the one on this machine."""
    _switch(HOSTED, on=False)


@hosted.command("enable")
def hosted_enable() -> None:
    """Allow hosted models again."""
    _switch(HOSTED, on=True)


def models() -> None:
    """Which models each tier uses, in order, what they cost, and what today has cost."""
    settings = get_settings()
    app = local()
    for tier, names in (
        (ModelTier.SMALL, settings.tier_small),
        (ModelTier.LARGE, settings.tier_large),
    ):
        typer.echo(tier.lower())
        for name in names:
            if name == "mock":
                typer.echo("  mock         a script, free")
                continue
            model = chosen(settings, name, tier)
            price = (
                "free, on this machine"
                if model.price.free
                else f"${model.price.input} in, ${model.price.output} out per million tokens"
            )
            if not settings.provider_configured(name):
                price = "skipped: it has no key"
            typer.echo(f"  {name:<11}  {model.model_id}  {price}")
    midnight = app.deps.clock.now().replace(hour=0, minute=0, second=0, microsecond=0)
    spent = asyncio.run(Spending(app.database).spent(since=midnight))
    typer.echo(f"today        {spent:.2f}c of {settings.max_cost_per_day_cents}c")
    typer.echo(f"prices from  {price_table().checked}")
