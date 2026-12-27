"""Four ways to think, on the same scenarios.

The model is a script, so every pattern is given the same answers to the same questions.
What differs is how often each one asks, and that is what this measures. It says nothing
about how a real model does in each: ``foreman eval --live`` asks one.

See ``docs/agent-architecture.md`` section 6.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from pydantic import BaseModel, ConfigDict

from foreman.bootstrap import Foreman, build
from foreman.eval.suite import OUTCOME, run_suite
from foreman.providers.mock import MockProvider
from foreman.runtime.patterns import PATTERNS
from foreman.scenarios import Scenario

__all__ = ["PatternRow", "compare_patterns", "render_patterns"]


class PatternRow(BaseModel):
    model_config = ConfigDict(frozen=True)

    pattern: str
    scenarios: int
    #: Scenarios that ended as they should, whatever path they took.
    right: int
    model_calls: float
    steps: float
    tokens: float


async def compare_patterns(names: Iterable[str] | None = None) -> list[PatternRow]:
    chosen = list(names) if names is not None else None
    rows = []
    for pattern in PATTERNS:

        def make(scenario: Scenario, pattern: str = pattern) -> Foreman:
            return build(
                world=scenario.world(), model=MockProvider(scenario.script()), pattern=pattern
            )

        results = (await run_suite(chosen, make=make)).results
        count = len(results)
        rows.append(
            PatternRow(
                pattern=pattern,
                scenarios=count,
                # How it got there is the pattern's own business. Where it ended is not.
                right=sum(all(c.ok for c in r.checks if c.name in OUTCOME) for r in results),
                model_calls=sum(r.model_calls for r in results) / count,
                steps=sum(len(r.trajectory.steps) for r in results) / count,
                tokens=sum(r.trajectory.tokens for r in results) / count,
            )
        )
    return rows


def render_patterns(rows: Sequence[PatternRow]) -> str:
    out = [
        "| Pattern | Right outcome | Model calls | Steps | Tokens |",
        "| --- | --- | --- | --- | --- |",
    ]
    out += [
        f"| `{r.pattern}` | {r.right} of {r.scenarios} | {r.model_calls:.1f} |"
        f" {r.steps:.1f} | {r.tokens:,.0f} |"
        for r in rows
    ]
    return "\n".join(
        [*out, "", "Averages per run. The model is scripted, so this compares the patterns alone."]
    )
