"""Command line entry point. A thin synchronous wrapper around an async core."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from typing import Annotated

import typer

from foreman import __version__
from foreman.bootstrap import Foreman
from foreman.commands import bench, measure, operate, serve, work
from foreman.commands.shared import TENANT, for_scenario, named, one_of, operator, stop
from foreman.core.config import get_settings
from foreman.core.errors import ForemanError
from foreman.models.agent_state import AgentState, RunLimits
from foreman.obs.tracing import JsonlSink
from foreman.obs.viewer import render_trace
from foreman.report import render_run
from foreman.runtime.patterns import PATTERNS
from foreman.runtime.protocol import RunRequest, Runtime
from foreman.scenarios import Scenario

app = typer.Typer(
    name="foreman",
    help="An enterprise agent platform that shows its work.",
    no_args_is_help=True,
    add_completion=False,
)

app.add_typer(work.runs, name="runs")
app.add_typer(work.reviews, name="reviews")
app.add_typer(bench.bench, name="bench")
app.add_typer(measure.judge, name="judge")
app.add_typer(measure.audit, name="audit")
app.add_typer(operate.tools, name="tools")
app.add_typer(operate.writes, name="writes")
app.add_typer(operate.hosted, name="hosted")
app.add_typer(operate.scenario, name="scenario")
app.add_typer(operate.index, name="index")
app.add_typer(operate.graph, name="graph")
app.add_typer(operate.store, name="warehouse")
app.add_typer(serve.keys, name="keys")
app.add_typer(serve.accounts, name="accounts")
app.command("eval")(measure.eval_)
for command in (
    measure.canary,
    measure.shadow,
    measure.metrics,
    measure.cost,
    measure.rules,
    measure.drift,
    operate.switches,
    operate.health,
    operate.ask,
    operate.models,
    operate.erase,
    operate.expire,
    serve.serve,
):
    app.command()(command)


@app.command()
def version() -> None:
    """Print the installed version."""
    typer.echo(f"foreman {__version__}")


@app.command()
def config() -> None:
    """Show the resolved configuration. Secrets are never printed."""
    s = get_settings()
    rows: list[tuple[str, str]] = [
        ("environment", s.env),
        ("runtime", s.runtime),
        ("small tier", " -> ".join(s.tier_small)),
        ("large tier", " -> ".join(s.tier_large)),
        ("max steps", str(s.max_steps)),
        ("budget per run", f"{s.max_cost_per_run_cents}c"),
        ("kill switch", "on" if s.kill_switch else "off"),
    ]
    width = max(len(k) for k, _ in rows)
    for key, value in rows:
        typer.echo(f"{key.ljust(width)}  {value}")

    # Report whether a credential is present, never what it holds.
    configured = [
        n
        for n in ("openai", "anthropic", "google", "groq", "openrouter")
        if s.provider_configured(n)
    ]
    typer.echo(f"{'providers with keys'.ljust(width)}  {', '.join(configured) or 'none'}")


@asynccontextmanager
async def _tools_over_mcp(foreman: Foreman, scenario: Scenario) -> AsyncIterator[Runtime]:
    try:
        from foreman.agent.mcp_client import FOREMAN, attach, stdio_session
    except ImportError:
        raise typer.BadParameter("--mcp needs the client: uv sync --group mcp") from None
    settings = get_settings()
    # Both processes work on one ERP ledger, one review queue and one audit chain.
    shared = {
        "FOREMAN_RUN_STORE_URL": settings.run_store_url,
        "FOREMAN_TRACE_DIR": settings.trace_dir,
        "FOREMAN_AUDIT_LOG": settings.audit_log,
    }
    options = ("--durable", "--scenario", scenario.name, "--tenant", TENANT)
    async with stdio_session(*options, environment=shared) as session:
        registry = foreman.empty_registry()
        await attach(registry, session, FOREMAN, foreman.pins)
        yield foreman.with_tools(registry)


@app.command()
def run(
    scenario: Annotated[str, typer.Option(help="Which situation to run.")],
    trace: Annotated[bool, typer.Option(help="Print the trace afterwards.")] = False,
    mcp: Annotated[
        bool, typer.Option(help="Reach the tools through the MCP server, in its own process.")
    ] = False,
    runtime: Annotated[str | None, typer.Option(help="native or langgraph.")] = None,
    pattern: Annotated[
        str | None, typer.Option(help="react, plan_execute, reflect or route.")
    ] = None,
) -> None:
    """Run a scenario against the mock systems and show what was decided."""
    chosen, settings = named(scenario), get_settings()

    chosen_engine = {
        "runtime": one_of("runtime", runtime or settings.runtime, ("native", "langgraph")),
        "pattern": one_of("pattern", pattern or settings.pattern, PATTERNS),
    }

    async def go() -> AgentState:
        foreman = for_scenario(chosen, **chosen_engine)
        async with (
            _tools_over_mcp(foreman, chosen) if mcp else nullcontext(foreman.runtime) as engine
        ):
            state = await deliver(engine)
        if foreman.notifier:
            await foreman.notifier.deliver_due()
        return state

    async def deliver(engine: Runtime) -> AgentState:
        limits = RunLimits(max_steps=settings.max_steps, max_tokens=settings.max_tokens_per_run)
        for _ in range(chosen.deliveries):
            handle = await engine.start(
                RunRequest(
                    po_number=chosen.po_number,
                    confirmation_id=chosen.confirmation_id,
                    caller=operator(),
                    scenario=chosen.name,
                    limits=limits,
                )
            )
        return await engine.state(handle.run_id)

    try:
        state = asyncio.run(go())
    except ForemanError as exc:
        raise stop(str(exc)) from None
    typer.echo(f"{chosen.name}: {chosen.summary}\n")
    typer.echo(render_run(state))
    if trace:
        spans = JsonlSink(settings.trace_dir).find(state.run_id)
        typer.echo(f"\n{render_trace(spans)}")
    typer.echo(f"\nforeman trace {state.run_id}")


@app.command()
def trace(
    run_id: Annotated[str, typer.Argument(help="A run ID, or the start of one.")],
    http: Annotated[bool, typer.Option(help="Include every HTTP call.")] = False,
) -> None:
    """Show what a run did, step by step."""
    spans = JsonlSink(get_settings().trace_dir).find(run_id)
    if not spans:
        typer.echo(f"No single trace matches {run_id}.", err=True)
        raise typer.Exit(1)
    typer.echo(render_trace(spans, connectors=http))


if __name__ == "__main__":  # pragma: no cover
    app()
