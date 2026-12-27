"""The comparisons, and what they may claim."""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

from foreman.cli import app
from foreman.eval.cost_benchmark import TARGET, compare_costs, render_costs, saving
from foreman.eval.pattern_benchmark import compare_patterns, render_patterns
from foreman.runtime.patterns import PATTERNS

#: An ordinary run, a mixed one, and one a person must decide.
SOME = ["happy-path", "price-variance", "conflicting-source"]


async def test_every_pattern_ends_in_the_same_place_at_a_different_price() -> None:
    rows = {r.pattern: r for r in await compare_patterns(SOME)}
    assert list(rows) == list(PATTERNS)
    assert all(r.right == r.scenarios == 3 for r in rows.values())
    # Planning once is cheaper than thinking every turn. Checking the work is dearer.
    assert rows["plan_execute"].tokens < rows["react"].tokens < rows["reflect"].tokens
    assert "| `reflect` | 3 of 3 |" in render_patterns(list(rows.values()))


async def test_routing_costs_less_than_the_large_model_and_more_than_nothing() -> None:
    rows = {r.setup: r for r in await compare_costs(SOME)}
    local, routed, frontier = rows["local only"], rows["routed"], rows["frontier only"]
    assert local.cents_per_run == 0 < routed.cents_per_run < frontier.cents_per_run
    assert (local.local_calls, frontier.local_calls) == (1, 0)
    assert all(r.passed == r.scenarios for r in rows.values())
    assert saving(list(rows.values())) == 1 - routed.cents_per_run / frontier.cents_per_run


async def test_a_run_nobody_needs_to_see_is_free() -> None:
    rows = await compare_costs(["happy-path"])
    assert saving(rows) == 1


async def test_a_missed_target_is_called_missed() -> None:
    rows = await compare_costs(["conflicting-source"])
    assert saving(rows) < TARGET
    text = render_costs(rows)
    assert "is missed" in text
    assert "cost and not quality" in text


@pytest.mark.parametrize(("floor", "code"), [("35", 0), ("99", 1)])
def test_the_saving_can_be_held_to_a_floor(floor: str, code: int) -> None:
    result = CliRunner().invoke(app, ["bench", "cost", "--at-least", floor])
    assert result.exit_code == code, result.output


def test_a_vendor_without_prices_cannot_be_compared() -> None:
    assert CliRunner().invoke(app, ["bench", "cost", "--vendor", "acme"]).exit_code == 2
