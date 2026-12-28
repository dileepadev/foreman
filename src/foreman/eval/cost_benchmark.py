"""What routing saves, on the golden suite.

The same scripted answers are given by models that carry real names and real prices, so
the bill is worked out from ``pricing.toml`` and nothing is spent. That measures which
work goes to which model, and what it would cost there. It cannot show that a smaller
model answers as well as a larger one, because here both read from the same script. For
that, run ``foreman eval --live`` with each of them.

See ``docs/models.md`` section 4.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from decimal import Decimal

from pydantic import BaseModel, ConfigDict

from foreman.bootstrap import Foreman, build
from foreman.core.types import Money
from foreman.eval.suite import run_suite
from foreman.providers.base import (
    CallOptions,
    LLMProvider,
    Message,
    ModelTier,
    ProviderResponse,
    ToolSchema,
)
from foreman.providers.cost import FREE, Price, Spending, price_table
from foreman.providers.mock import MockProvider
from foreman.providers.router import Router
from foreman.scenarios import Scenario

__all__ = ["TARGET", "CostRow", "compare_costs", "render_costs", "saving"]

#: What routing has to save on this suite. The plan said 60%, before anybody had measured it.
#: The suite is mostly exceptions, which are the runs that need the large model. See ADR-031.
TARGET = Decimal("0.35")


class CostRow(BaseModel):
    model_config = ConfigDict(frozen=True)

    setup: str
    models: str
    scenarios: int
    passed: int
    cents_per_run: Money
    #: Share of the calls that went to a model on this machine.
    local_calls: float


class _Dressed:
    """A script that answers under a real model's name, at its price."""

    def __init__(self, script: LLMProvider, name: str, tier: ModelTier, calls: Counter[str]):
        size = "small" if tier is ModelTier.SMALL else "large"
        self.name = name
        self.model_id = price_table().defaults[name][size]  # type: ignore[index]
        self.tier = tier
        self.local = name == "ollama"
        self.price: Price = FREE if self.local else price_table().price(name, self.model_id)
        # The script has a context of its own, and it is not what is being compared.
        self.capabilities = script.capabilities
        self._script = script
        self._calls = calls

    async def complete(
        self,
        messages: list[Message],
        *,
        tools: list[ToolSchema] | None = None,
        response_model: type[BaseModel] | None = None,
        options: CallOptions,
    ) -> ProviderResponse:
        answer = await self._script.complete(
            messages, tools=tools, response_model=response_model, options=options
        )
        self._calls["local" if self.local else "hosted"] += 1
        return answer.model_copy(
            update={
                "provider": self.name,
                "model": self.model_id,
                "tier": self.tier,
                "cost_cents": self.price.cost(answer.usage),
            }
        )


Setup = Callable[[LLMProvider, Counter[str]], LLMProvider]


def _setups(vendor: str) -> dict[str, Setup]:
    def local(script: LLMProvider, calls: Counter[str]) -> LLMProvider:
        return Router([_Dressed(script, "ollama", ModelTier.SMALL, calls)], [], Spending())

    def routed(script: LLMProvider, calls: Counter[str]) -> LLMProvider:
        return Router(
            [_Dressed(script, "ollama", ModelTier.SMALL, calls)],
            [_Dressed(script, vendor, ModelTier.LARGE, calls)],
            Spending(),
        )

    def frontier(script: LLMProvider, calls: Counter[str]) -> LLMProvider:
        # No router: this is what it costs to send everything to the best model.
        return _Dressed(script, vendor, ModelTier.LARGE, calls)

    return {"local only": local, "routed": routed, "frontier only": frontier}


async def compare_costs(
    names: Iterable[str] | None = None, *, vendor: str = "anthropic"
) -> list[CostRow]:
    chosen = list(names) if names is not None else None
    rows = []
    for setup, dress in _setups(vendor).items():
        calls: Counter[str] = Counter()

        def make(scenario: Scenario, dress: Setup = dress, calls: Counter[str] = calls) -> Foreman:
            script = MockProvider(scenario.script())
            return build(world=scenario.world(), model=dress(script, calls))

        report = await run_suite(chosen, make=make)
        rows.append(
            CostRow(
                setup=setup,
                models=report.model,
                scenarios=len(report.results),
                passed=sum(r.passed for r in report.results),
                cents_per_run=report.cost_cents / len(report.results),
                local_calls=calls["local"] / max(1, calls.total()),
            )
        )
    return rows


def saving(rows: Sequence[CostRow]) -> Decimal:
    """What routing saves against sending everything to the large model."""
    costs = {r.setup: r.cents_per_run for r in rows}
    return 1 - costs["routed"] / costs["frontier only"]


def render_costs(rows: Sequence[CostRow]) -> str:
    saved = saving(rows)
    out = [
        "| Setup | Models | Passed | Cost per run | Calls on this machine |",
        "| --- | --- | --- | --- | --- |",
    ]
    out += [
        f"| {r.setup} | `{r.models}` | {r.passed} of {r.scenarios} |"
        f" {r.cents_per_run:.3f}c | {r.local_calls:.0%} |"
        for r in rows
    ]
    return "\n".join(
        [
            *out,
            "",
            f"Routing saves {saved:.0%} against the large model alone. The target of "
            f"{TARGET:.0%} is {'met' if saved >= TARGET else 'missed'}.",
            f"Prices of {price_table().checked}. The answers are scripted, so this compares "
            "cost and not quality. Vendors' prompt caches are left out, and they would make "
            "both hosted setups cheaper.",
        ]
    )
