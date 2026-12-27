"""What a call costs, and whether it may be made.

Every limit here is checked before the call. A budget discovered after the spend is a
report. What a call will cost is not known yet at that point, so the most it could cost is
held against the limit, and the real cost replaces it afterwards.

A spending limit set on the key itself, at the vendor, is the one that holds when this
file has a bug. See ``docs/models.md`` section 6.
"""

from __future__ import annotations

import asyncio
import tomllib
from datetime import datetime
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from foreman.core.errors import BudgetExceeded, PermanentError
from foreman.core.types import Money
from foreman.governance.audit import AuditLog
from foreman.providers.base import CallOptions, ModelTier, StepKind, Usage
from foreman.utils.clock import Clock, SystemClock
from foreman.utils.sqlite import Database

__all__ = [
    "FREE",
    "CostRecord",
    "Hold",
    "Price",
    "PriceTable",
    "Rates",
    "Spending",
    "UnknownModel",
    "price_table",
]

PRICING = Path(__file__).with_name("pricing.toml")
#: Dollars per million tokens to cents per token.
_CENTS_PER_TOKEN = Decimal(100) / Decimal(1_000_000)


class UnknownModel(PermanentError):  # noqa: N818
    """There is no price for this model, so nothing could say when to stop."""


class Rates(BaseModel):
    """Dollars per million tokens."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    input: Money = Field(ge=0)
    output: Money = Field(ge=0)
    cached: Money | None = Field(default=None, ge=0)
    cache_write: Money | None = Field(default=None, ge=0)

    def cents(self, usage: Usage) -> Decimal:
        fresh = max(0, usage.input_tokens - usage.cached_tokens - usage.cache_write_tokens)
        dollars = (
            fresh * self.input
            + usage.cached_tokens * (self.input if self.cached is None else self.cached)
            + usage.cache_write_tokens
            * (self.input if self.cache_write is None else self.cache_write)
            + usage.output_tokens * self.output
        )
        return dollars * _CENTS_PER_TOKEN


class LongPrompt(Rates):
    tokens: int = Field(gt=0)


class Price(Rates):
    """One model's row in ``pricing.toml``."""

    context: int = Field(gt=0)
    effort: str | None = None
    thinking_room: int = Field(default=0, ge=0)
    temperature: bool = False
    above: LongPrompt | None = None
    #: Runs on this machine, or is a script.
    free: bool = False

    def rates_for(self, prompt_tokens: int) -> Rates:
        return self.above if self.above and prompt_tokens > self.above.tokens else self

    def cost(self, usage: Usage) -> Decimal:
        """In cents. What the vendor reports wins over what we work out."""
        if usage.reported_cost_cents is not None:
            return usage.reported_cost_cents
        return self.rates_for(usage.input_tokens).cents(usage)

    def at_most(self, prompt_tokens: int, output_tokens: int) -> Decimal:
        """The highest bill this call could bring, in cents."""
        rates = self.rates_for(prompt_tokens)
        dearest = max(rates.input, rates.cache_write or Decimal(0))
        output = output_tokens + self.thinking_room
        return (prompt_tokens * dearest + output * rates.output) * _CENTS_PER_TOKEN


#: For a model that costs nothing to call. Zero is recorded, not left out.
FREE = Price(input=Decimal(0), output=Decimal(0), context=16_384, temperature=True, free=True)


class PriceTable(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    checked: str
    defaults: dict[str, dict[Literal["small", "large"], str]]
    models: dict[str, dict[str, Price]]

    def price(self, provider: str, model_id: str) -> Price:
        found = self.models.get(provider, {}).get(model_id)
        if found is None:
            known = ", ".join(sorted(self.models.get(provider, {}))) or "none"
            raise UnknownModel(
                f"no price for {provider} model {model_id!r} in pricing.toml (known: {known}). "
                "Add its price before using it: without one, no spending limit would hold."
            )
        return found


@lru_cache(maxsize=1)
def price_table() -> PriceTable:
    return PriceTable.model_validate(tomllib.loads(PRICING.read_text(encoding="utf-8")))


class CostRecord(BaseModel):
    """One call, answered or not."""

    model_config = ConfigDict(frozen=True)

    at: datetime
    run_id: str
    tenant_id: str
    step: StepKind
    provider: str
    model: str
    tier: ModelTier
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    cost_cents: Money = Decimal(0)
    latency_ms: int = 0
    #: ``ok``, or why there was no answer.
    outcome: str = "ok"


class Hold(BaseModel):
    """Money set aside for a call in progress."""

    model_config = ConfigDict(frozen=True)

    run_id: str
    tenant_id: str
    cents: Money


_COLUMNS = list(CostRecord.model_fields)
_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS model_costs ({", ".join(f"{c} TEXT NOT NULL" for c in _COLUMNS)});
CREATE INDEX IF NOT EXISTS model_costs_at ON model_costs (at, tenant_id);
CREATE INDEX IF NOT EXISTS model_costs_run ON model_costs (run_id);
"""


class Spending:
    """Records what every call cost, and refuses the call that would cost too much."""

    def __init__(
        self,
        db: Database | None = None,
        *,
        per_run_cents: int = 10,
        per_day_cents: int = 100,
        clock: Clock | None = None,
        audit: AuditLog | None = None,
    ) -> None:
        self._db = db or Database()
        self._db.script(_SCHEMA)
        self._per_run = Decimal(per_run_cents)
        self._per_day = Decimal(per_day_cents)
        self._clock = clock or SystemClock()
        self._audit = audit
        self._held: list[Hold] = []
        self._told: set[tuple[str, str]] = set()
        self._lock = asyncio.Lock()

    async def hold(self, options: CallOptions, cents: Decimal) -> Hold:
        """Set aside the most a call could cost, or raise because there is not enough left."""
        async with self._lock:
            await self._check(options, cents)
            hold = Hold(run_id=options.run_id, tenant_id=options.tenant_id, cents=cents)
            self._held.append(hold)
            return hold

    async def left(self, options: CallOptions) -> Decimal:
        """What this call may still cost, in cents."""
        async with self._lock:
            run = await self._run(options.run_id) if options.run_id else Decimal(0)
            return min(self._per_run - run, self._per_day - await self._day())

    async def settle(self, hold: Hold | None, record: CostRecord) -> None:
        """Replace what was held with what it cost."""
        async with self._lock:
            row = [str(v) for v in record.model_dump(mode="json").values()]
            marks = ", ".join("?" * len(row))
            await self._db.aexecute(f"INSERT INTO model_costs VALUES ({marks})", row)
            self.release(hold)

    def release(self, hold: Hold | None) -> None:
        # By identity. Two calls of one run can hold the same amount.
        self._held = [h for h in self._held if h is not hold]

    async def spent(self, tenant_id: str | None = None, *, since: datetime) -> Decimal:
        """In cents, on every call that was made. Not only the ones inside a run."""
        where, args = "at >= ?", [since.isoformat()]
        if tenant_id is not None:
            where, args = f"{where} AND tenant_id = ?", [*args, tenant_id]
        return await self._sum(where, args)

    async def records(self, run_id: str) -> list[CostRecord]:
        rows = await self._db.aquery("SELECT * FROM model_costs WHERE run_id = ?", (run_id,))
        return [CostRecord.model_validate(dict(zip(_COLUMNS, row, strict=True))) for row in rows]

    async def _sum(self, where: str, args: list[str]) -> Decimal:
        rows = await self._db.aquery(f"SELECT cost_cents FROM model_costs WHERE {where}", args)
        return sum((Decimal(cents) for (cents,) in rows), Decimal(0))

    async def _run(self, run_id: str) -> Decimal:
        held = sum((h.cents for h in self._held if h.run_id == run_id), Decimal(0))
        return held + await self._sum("run_id = ?", [run_id])

    async def _day(self) -> Decimal:
        midnight = self._clock.now().replace(hour=0, minute=0, second=0, microsecond=0)
        held = sum((h.cents for h in self._held), Decimal(0))
        return held + await self.spent(since=midnight)

    async def _check(self, options: CallOptions, cents: Decimal) -> None:
        if options.run_id:
            spent = await self._run(options.run_id)
            if spent + cents > self._per_run:
                await self._refuse(options, "run", spent, cents, self._per_run)
        spent = await self._day()
        if spent + cents > self._per_day:
            await self._refuse(options, "global_daily", spent, cents, self._per_day)

    async def _refuse(
        self,
        options: CallOptions,
        scope: Literal["run", "global_daily"],
        spent: Decimal,
        cents: Decimal,
        limit: Decimal,
    ) -> None:
        what = "this run" if scope == "run" else "today, for everybody"
        why = (
            f"{spent:.2f}c of {limit}c is spent or held for {what}, "
            f"and a call may cost {cents:.2f}c"
        )
        about = (scope, options.run_id if scope == "run" else str(self._clock.now().date()))
        if self._audit is not None and about not in self._told:
            self._told.add(about)
            await self._audit.arecord(
                tenant_id=options.tenant_id,
                principal="system:budget",
                action=f"budget:{scope}",
                decision="denied",
                reason=why,
                run_id=options.run_id or None,
            )
        raise BudgetExceeded(why, scope=scope, spent_cents=int(spent), limit_cents=int(limit))
