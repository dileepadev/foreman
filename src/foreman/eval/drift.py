"""Systems get worse with no change to the code. This is how to notice.

A supplier changes its form, orders shift with the season, a provider swaps the model
behind a name. What matters is how fast a number moved, not how large it is.

See ``docs/evaluation.md`` section 7.
"""

from __future__ import annotations

import hashlib
import math
import re
import sqlite3
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from foreman.obs.warehouse import Warehouse
from foreman.providers.base import CallOptions, LLMProvider, Message, StepKind
from foreman.providers.router import Router
from foreman.utils.clock import Clock, SystemClock
from foreman.utils.sqlite import Database

__all__ = [
    "CANARIES",
    "Canary",
    "CanaryHistory",
    "CanaryReport",
    "Drift",
    "Shift",
    "drift",
    "each_model",
    "moved",
    "psi",
    "psi_numeric",
    "run_canaries",
]

STABLE, DRIFTED = 0.10, 0.25
#: Fewer runs than this and any share is mostly noise.
ENOUGH = 30


def psi(before: Mapping[str, int], after: Mapping[str, int]) -> float:
    """Population Stability Index of two sets of counts. Under 0.10 is stable.

    A category missing from one side is counted as half an observation, so something
    new is a large shift and not a division by zero.
    """
    keys = before.keys() | after.keys()
    if not keys or not sum(before.values()) or not sum(after.values()):
        return 0.0
    a = {k: max(before.get(k, 0), 0.5) for k in keys}
    b = {k: max(after.get(k, 0), 0.5) for k in keys}
    total_a, total_b = sum(a.values()), sum(b.values())
    return sum(
        (b[k] / total_b - a[k] / total_a) * math.log((b[k] / total_b) / (a[k] / total_a))
        for k in keys
    )


def psi_numeric(before: Sequence[float], after: Sequence[float], *, bins: int = 10) -> float:
    """The same for a number, cut where the baseline's own quantiles fall."""
    if not before or not after:
        return 0.0
    ordered = sorted(before)
    edges = sorted({ordered[len(ordered) * i // bins] for i in range(1, bins)})

    def count(values: Sequence[float]) -> Counter[str]:
        return Counter(str(sum(v >= e for e in edges)) for v in values)

    return psi(count(before), count(after))


def moved(before: tuple[int, int], after: tuple[int, int]) -> float | None:
    """How surely a rate changed, in standard errors. ``None`` with too little to go on.

    Each side is ``(how many, out of)``. Beyond 2 is worth a look, whatever the rate is.
    """
    (a, n), (b, m) = before, after
    if n < ENOUGH or m < ENOUGH:
        return None
    pooled = (a + b) / (n + m)
    error = math.sqrt(pooled * (1 - pooled) * (1 / n + 1 / m))
    return (b / m - a / n) / error if error else 0.0


class Shift(BaseModel):
    what: str
    kind: Literal["input", "output", "cost"]
    measure: Literal["psi", "z"]
    #: ``None`` when there is too little data to say.
    value: float | None
    verdict: Literal["stable", "moving", "drifted", "too little data"]


class Drift(BaseModel):
    before_runs: int
    after_runs: int
    shifts: list[Shift] = Field(default_factory=list)

    @property
    def drifted(self) -> list[Shift]:
        return [s for s in self.shifts if s.verdict == "drifted"]


def _by_psi(
    what: str, kind: Literal["input", "output", "cost"], value: float, enough: bool
) -> Shift:
    if not enough:
        return Shift(what=what, kind=kind, measure="psi", value=None, verdict="too little data")
    verdict: Literal["stable", "moving", "drifted"] = (
        "stable" if value < STABLE else "moving" if value < DRIFTED else "drifted"
    )
    return Shift(what=what, kind=kind, measure="psi", value=round(value, 4), verdict=verdict)


def _by_rate(what: str, before: tuple[int, int], after: tuple[int, int]) -> Shift:
    z = moved(before, after)
    if z is None:
        return Shift(what=what, kind="output", measure="z", value=None, verdict="too little data")
    verdict: Literal["stable", "moving", "drifted"] = (
        "stable" if abs(z) < 2 else "moving" if abs(z) < 3 else "drifted"
    )
    return Shift(what=what, kind="output", measure="z", value=round(z, 2), verdict=verdict)


def drift(
    warehouse: Warehouse, *, split: datetime, since: datetime, tenant_id: str | None = None
) -> Drift:
    """Compare the runs from ``since`` to ``split`` with the runs after it."""

    def rows(table: str, columns: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        def between(start: datetime, end: datetime | None) -> list[dict[str, Any]]:
            sql = f"SELECT {columns} FROM {table} WHERE started_at >= ?"
            args: list[Any] = [start]
            if table == "silver_runs":
                sql += " AND mode = 'live'"
            if end is not None:
                sql, args = sql + " AND started_at < ?", [*args, end]
            if tenant_id is not None:
                sql, args = sql + " AND tenant_id = ?", [*args, tenant_id]
            return warehouse.query(sql, args)

        return between(since, split), between(split, None)

    before, after = rows("silver_runs", "supplier_id, order_value, status, stop_reason, cost_cents")
    rules_before, rules_after = rows("silver_decisions", "rule")
    enough = len(before) >= ENOUGH and len(after) >= ENOUGH

    def counts(found: list[dict[str, Any]], key: str) -> Counter[str]:
        return Counter(str(r[key]) for r in found)

    def numbers(found: list[dict[str, Any]], key: str) -> list[float]:
        # Compared and never added up, so a float is fine here even for money.
        return [float(r[key]) for r in found if r[key] is not None]

    def rate(
        found: list[dict[str, Any]], test: Callable[[dict[str, Any]], bool]
    ) -> tuple[int, int]:
        return sum(1 for r in found if test(r)), len(found)

    def shape(what: str, key: str, kind: Literal["input", "output", "cost"]) -> Shift:
        return _by_psi(what, kind, psi_numeric(numbers(before, key), numbers(after, key)), enough)

    mix = psi(counts(before, "supplier_id"), counts(after, "supplier_id"))
    fired = psi(counts(rules_before, "rule"), counts(rules_after, "rule"))
    return Drift(
        before_runs=len(before),
        after_runs=len(after),
        shifts=[
            _by_psi("supplier mix", "input", mix, enough),
            shape("order value", "order_value", "input"),
            _by_psi("rules that fired", "output", fired, enough),
            *(
                _by_rate(name, rate(before, test), rate(after, test))
                for name, test in (
                    ("escalation rate", lambda r: r["status"] == "ESCALATED"),
                    ("block rate", lambda r: r["status"] == "BLOCKED"),
                    ("step limit rate", lambda r: r["stop_reason"] == "MAX_STEPS"),
                )
            ),
            shape("cost per run", "cost_cents", "cost"),
        ],
    )


# --- Canaries -----------------------------------------------------------------------------


class Canary(BaseModel):
    """A fixed question with an answer that does not change."""

    name: str
    ask: str
    #: A pattern the answer must match in full, ignoring case and outer spaces.
    expect: str


CANARIES = (
    Canary(
        name="arithmetic", ask="What is 17 times 23? Reply with the number only.", expect=r"391\.?"
    ),
    Canary(
        name="copying",
        ask="Repeat this part number exactly and nothing else: WDG-003-B",
        expect=r"WDG-003-B\.?",
    ),
    Canary(
        name="format",
        ask='Reply with this JSON and nothing else: {"lines": 3, "ok": true}',
        expect=r'(?:```(?:json)?\s*)?\{\s*"lines":\s*3,\s*"ok":\s*true\s*\}(?:\s*```)?',
    ),
    Canary(
        name="comparison",
        ask="Which is larger, 9.11 or 9.9? Reply with the number only.",
        expect=r"9\.90?\.?",
    ),
    Canary(
        name="date",
        ask="Write 4 March 2026 as YYYY-MM-DD and nothing else.",
        expect=r"2026-03-04\.?",
    ),
)


class CanaryReport(BaseModel):
    provider: str
    #: The name we asked for, and the name that came back. An alias hides the second.
    model: str
    served_by: str
    passed: list[str] = Field(default_factory=list)
    failed: dict[str, str] = Field(default_factory=dict)
    fingerprint: str = ""
    at: datetime
    #: Set when the same model answered differently the last time.
    changed_since: datetime | None = None

    @property
    def ok(self) -> bool:
        return not self.failed


def each_model(model: LLMProvider) -> list[LLMProvider]:
    """The models behind a router. One change among several would hide in a joint answer."""
    return model.each() if isinstance(model, Router) else [model]


async def run_canaries(model: LLMProvider, *, clock: Clock | None = None) -> CanaryReport:
    answers: dict[str, str] = {}
    report = CanaryReport(
        provider=model.name,
        model=model.model_id,
        served_by="",
        at=(clock or SystemClock()).now(),
    )
    for canary in CANARIES:
        response = await model.complete(
            [Message(role="user", content=canary.ask)],
            options=CallOptions(
                step=StepKind.CANARY, max_output_tokens=200, tenant_id="canary", feeds_write=True
            ),
        )
        report.served_by = response.model
        said = answers[canary.name] = response.content.strip()
        if re.fullmatch(canary.expect, said, re.IGNORECASE):
            report.passed.append(canary.name)
        else:
            report.failed[canary.name] = said[:200]
    told = "\n".join([report.served_by, *(f"{k}={v}" for k, v in sorted(answers.items()))])
    report.fingerprint = hashlib.sha256(told.encode()).hexdigest()[:16]
    return report


class CanaryHistory:
    """Remembers the answers, so a change shows the next morning and not the next week."""

    def __init__(self, db: Database | None = None) -> None:
        self._db = db or Database()
        self._db.script(
            "CREATE TABLE IF NOT EXISTS canaries (provider TEXT, model TEXT, at TEXT,"
            " fingerprint TEXT, body TEXT NOT NULL)"
        )

    async def note(self, report: CanaryReport) -> CanaryReport:
        rows = await self._db.aquery(
            "SELECT at, fingerprint FROM canaries WHERE provider = ? AND model = ?"
            " ORDER BY at DESC LIMIT 1",
            (report.provider, report.model),
        )
        if rows and rows[0][1] != report.fingerprint:
            report = report.model_copy(update={"changed_since": datetime.fromisoformat(rows[0][0])})

        def keep(db: sqlite3.Connection) -> None:
            db.execute(
                "INSERT INTO canaries VALUES (?, ?, ?, ?, ?)",
                (
                    report.provider,
                    report.model,
                    report.at.isoformat(),
                    report.fingerprint,
                    report.model_dump_json(),
                ),
            )

        await self._db.awrite(keep)
        return report
