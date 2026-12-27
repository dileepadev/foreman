"""Comparisons that decide a design. They cost nothing, because the model is a script."""

from __future__ import annotations

import asyncio
from typing import Annotated

import typer

from foreman.commands.shared import one_of
from foreman.eval import cost_benchmark, pattern_benchmark
from foreman.providers.cost import price_table

bench = typer.Typer(help="Compare agent patterns, and what routing saves.")


@bench.command("patterns")
def patterns() -> None:
    """How often each pattern asks the model to reach the same result."""
    rows = asyncio.run(pattern_benchmark.compare_patterns())
    typer.echo(pattern_benchmark.render_patterns(rows))
    if any(r.right < r.scenarios for r in rows):
        raise typer.Exit(1)


@bench.command("cost")
def cost(
    vendor: Annotated[str, typer.Option(help="Whose large model to compare with.")] = "anthropic",
    at_least: Annotated[
        int, typer.Option(help="Fail when routing saves less than this percentage.")
    ] = 0,
) -> None:
    """The golden suite priced three ways: local, routed, and the large model alone."""
    one_of("vendor", vendor, sorted(price_table().models))
    rows = asyncio.run(cost_benchmark.compare_costs(vendor=vendor))
    typer.echo(cost_benchmark.render_costs(rows))
    if cost_benchmark.saving(rows) * 100 < at_least:
        raise typer.Exit(1)
