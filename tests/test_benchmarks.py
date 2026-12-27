"""The comparisons, and what they may claim."""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

from foreman.cli import app
from foreman.eval.cost_benchmark import TARGET, compare_costs, render_costs, saving
from foreman.eval.pattern_benchmark import compare_patterns, render_patterns
from foreman.eval.reading_benchmark import (
    Reading,
    Sample,
    accuracy,
    load_samples,
    read_samples,
    render_readings,
)
from foreman.providers.base import StepKind
from foreman.providers.mock import MockProvider, Turn
from foreman.runtime.patterns import PATTERNS
from foreman.runtime.steps import CRITIQUE_BELOW
from foreman.utils.clock import FakeClock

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


# --- Reading ------------------------------------------------------------------------------


def _said(sample: Sample, **changes: object) -> dict[str, object]:
    """What a perfect reader returns for a sample, with changes to the first line."""
    lines: list[dict[str, object]] = [
        {
            "line_ref": a.ref,
            "sku": a.sku,
            "confirmed_quantity": a.quantity,
            "unit_price": str(a.price),
            "promised_date": a.due.isoformat() if a.due else None,
            "remainder_date": a.rest.isoformat() if a.rest else None,
            "extraction_confidence": 0.4 if a.doubtful else 0.97,
        }
        for a in sample.line
    ]
    lines[0] |= changes
    return {"lines": lines}


async def _read(samples: list[Sample], *answers: dict[str, object]) -> list[Reading]:
    turns = iter(answers)
    script = {StepKind.EXTRACT: lambda *_: Turn(data=next(turns))}
    return await read_samples(MockProvider(script), samples, clock=FakeClock())


async def test_a_perfect_reader_scores_everything_and_every_figure_is_on_the_page() -> None:
    samples = load_samples()
    readings = await _read(samples, *(_said(s) for s in samples))
    assert accuracy(readings) == 1
    # The check that lowers a confidence found every answer in its document.
    assert [r.unnoticed for r in readings] == [[]] * len(samples)
    text = render_readings(readings, "someone")
    assert "100.0% of" in text
    assert "0 wrong or unreadable fields passed as sure" in text


async def test_an_invented_figure_is_wrong_and_does_not_pass_as_sure() -> None:
    (sample,) = [s for s in load_samples() if s.name == "plain table"]
    (found,) = await _read([sample], _said(sample, unit_price="11.99"))
    assert found.wrong == ["WDG-101-A price: 11.99, not 11.75"]
    assert found.unnoticed == []
    assert found.right == found.fields - 1


async def test_a_wrong_figure_that_is_on_the_page_passes_and_is_reported() -> None:
    """The total of the line is in the document, so only the answer shows the mistake."""
    (sample,) = [s for s in load_samples() if s.name == "line totals"]
    (found,) = await _read([sample], _said(sample, unit_price="1100.00"))
    assert found.unnoticed == ["CPL-030-B price: 1100.00, not 27.50"]
    assert "**Passed as sure:** CPL-030-B" in render_readings([found], "someone")


async def test_a_guess_at_a_smudge_is_only_right_when_it_is_doubted() -> None:
    (sample,) = [s for s in load_samples() if s.name == "smudged scan"]
    said = _said(sample)
    said["lines"][1]["extraction_confidence"] = 0.95  # type: ignore[index]
    # The check against the page doubts it, however sure the reader was.
    (found,) = await _read([sample], said)
    assert found.unnoticed == []
    assert found.lines[1][0] < CRITIQUE_BELOW
    # Without the question mark nothing is wrong with the figure, and only the answer knows.
    clear = sample.model_copy(update={"text": sample.text.replace("0.3?", "0.3 ")})
    (found,) = await _read([clear], said)
    assert found.unnoticed == ["NUT-010-H cannot be read, and was read as sure"]


async def test_lines_left_out_or_made_up_count_against_the_reader() -> None:
    (sample,) = [s for s in load_samples() if s.name == "plain table"]
    (found,) = await _read([sample], _said(sample, sku="WDG-999-Z"))
    assert "WDG-101-A was not read" in found.wrong
    assert "WDG-999-Z is not in the document" in found.wrong


def test_the_scripted_model_is_not_asked_to_read() -> None:
    result = CliRunner().invoke(app, ["bench", "reading"])
    assert result.exit_code == 1
    assert "Name a real one" in result.output
