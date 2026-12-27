"""Comparisons that decide a design. Two are scripted and cost nothing. One asks a model."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Annotated

import typer

from foreman.bootstrap import build
from foreman.commands.shared import keep, one_of, stop
from foreman.core.config import get_settings
from foreman.eval import cost_benchmark, pattern_benchmark, reading_benchmark
from foreman.providers.cost import price_table

bench = typer.Typer(help="Compare agent patterns, what routing saves, and how well a model reads.")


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


@bench.command("reading")
def reading(
    report: Annotated[Path | None, typer.Option(help="Also write the report here.")] = None,
) -> None:
    """How well the small model reads supplier documents. It asks the one in the settings."""
    settings = get_settings()
    if settings.tier_small[0] == "mock":
        raise stop(
            "The scripted model does not read, it recites. Name a real one, which may be free:\n"
            "FOREMAN_TIER_SMALL='[\"ollama\"]' FOREMAN_TIER_LARGE='[\"ollama\"]'"
        )
    model = build(models=settings).deps.model

    def said(done: reading_benchmark.Reading) -> None:
        typer.echo(f"{done.right:>3} of {done.fields:<3} {done.name}", err=True)

    readings = asyncio.run(reading_benchmark.read_samples(model, on_done=said))
    text = reading_benchmark.render_readings(readings, model.model_id)
    typer.echo(text)
    if report:
        keep(report, text)
    if reading_benchmark.accuracy(readings) < reading_benchmark.TARGET or any(
        r.unnoticed for r in readings
    ):
        raise typer.Exit(1)
