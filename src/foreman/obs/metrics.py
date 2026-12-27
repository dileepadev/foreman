"""The numbers the system is judged by.

``auto_resolution_rate`` and ``silent_error_rate`` are one line in every report. Loosen
a threshold and both go up, so either of them alone is a way to fool yourself. And a
silent-error rate comes with how much was checked, because zero found among zero
checked is not zero.

See ``docs/observability.md`` sections 5 and 6.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from foreman.obs.warehouse import Warehouse

__all__ = ["Alert", "Kpis", "alerts", "cost_by", "measure", "render_kpis", "unfired_rules"]


class Kpis(BaseModel):
    model_config = ConfigDict(frozen=True)

    runs: int = 0

    # Outcome
    auto_resolution_rate: float | None = None
    #: Lines written with no person involved that a person or a reference says were wrong.
    silent_error_rate: float | None = None
    silent_errors: int = 0
    #: Of the lines finished alone, how many anybody checked.
    checked_lines: int = 0
    unattended_lines: int = 0
    escalation_rate: float | None = None
    escalation_precision: float | None = None
    escalation_recall: float | None = None
    block_rate: float | None = None

    # Behaviour
    steps_p50: float | None = None
    steps_p95: float | None = None
    tool_failure_rate: dict[str, float] = Field(default_factory=dict)
    connector_retry_rate: float | None = None
    cycle_detection_rate: float | None = None
    stop_reasons: dict[str, int] = Field(default_factory=dict)
    guardrail_triggers: dict[str, int] = Field(default_factory=dict)
    unauthorised_writes: int = 0

    # Cost and performance
    cost_per_run_cents: Decimal | None = None
    cost_per_run_cents_p95: Decimal | None = None
    tokens_per_run: float | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cached_token_share: float | None = None
    response_cache_hit_rate: float | None = None
    small_tier_share: float | None = None
    latency_ms_p50: float | None = None
    latency_ms_p95: float | None = None
    latency_ms_p99: float | None = None


def _window(
    tenant_id: str | None, since: datetime | None, until: datetime | None
) -> tuple[str, list[Any]]:
    where, args = ["true"], list[Any]()
    for column, sign, value in (
        ("tenant_id", "=", tenant_id),
        ("started_at", ">=", since),
        ("started_at", "<", until),
    ):
        if value is not None:
            where.append(f"{column} {sign} ?")
            args.append(value)
    return " AND ".join(where), args


def measure(
    warehouse: Warehouse,
    *,
    tenant_id: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> Kpis:
    """Everything above, for one tenant and one stretch of time, or for all of both."""
    where, args = _window(tenant_id, since, until)
    (runs,) = warehouse.query(
        f"""
        SELECT count(*) AS runs,
            avg((status = 'COMPLETED' AND human_decisions = 0)::INT) AS auto_resolution_rate,
            avg((status = 'ESCALATED')::INT) AS escalation_rate,
            avg((status = 'BLOCKED')::INT) AS block_rate,
            quantile_cont(steps, 0.5) AS steps_p50, quantile_cont(steps, 0.95) AS steps_p95,
            avg((stop_reason = 'CYCLE_DETECTED')::INT) AS cycle_detection_rate,
            avg(cost_cents)::DECIMAL(18, 6) AS cost_per_run_cents,
            quantile_cont(cost_cents, 0.95)::DECIMAL(18, 6) AS cost_per_run_cents_p95,
            avg(tokens) AS tokens_per_run, coalesce(sum(input_tokens), 0)::BIGINT AS input_tokens,
            coalesce(sum(output_tokens), 0)::BIGINT AS output_tokens,
            sum(cached_tokens) / nullif(sum(input_tokens), 0) AS cached_token_share,
            sum(cached_calls) / nullif(sum(model_calls), 0) AS response_cache_hit_rate,
            sum(small_calls) / nullif(sum(model_calls), 0) AS small_tier_share,
            quantile_cont(duration_ms, 0.5) AS latency_ms_p50,
            quantile_cont(duration_ms, 0.95) AS latency_ms_p95,
            quantile_cont(duration_ms, 0.99) AS latency_ms_p99
        FROM silver_runs WHERE mode = 'live' AND {where}""",
        args,
    )
    (lines,) = warehouse.query(
        f"""
        WITH truth AS (
            SELECT tenant_id, run_id, line_id, bool_or(needs_human) AS needs_human,
                bool_and(correct) AS correct
            FROM silver_labels GROUP BY ALL
        ), seen AS (
            SELECT d.*, t.needs_human, t.correct,
                d.line_status IN ('CONFIRMED', 'PARTIALLY_CONFIRMED') AS unattended,
                d.line_status = 'ESCALATED' AS sent, t.run_id IS NOT NULL AS labelled
            FROM silver_decisions d LEFT JOIN truth t USING (tenant_id, run_id, line_id)
            WHERE {where}
        )
        SELECT count(*) FILTER (unattended) AS unattended_lines,
            count(*) FILTER (unattended AND labelled) AS checked_lines,
            count(*) FILTER (unattended AND (needs_human OR correct = false)) AS silent_errors,
            avg(needs_human::INT) FILTER (sent AND labelled) AS escalation_precision,
            -- A blocked line stopped and waits for someone, so a person did get it.
            avg((NOT unattended)::INT) FILTER (needs_human) AS escalation_recall
        FROM seen""",
        args,
    )
    tools = warehouse.query(
        f"SELECT tool, avg((NOT ok)::INT) AS rate FROM silver_tool_calls WHERE {where}"
        " GROUP BY tool ORDER BY tool",
        args,
    )
    (http,) = warehouse.query(
        f"SELECT sum(retries) / nullif(count(*), 0) AS rate FROM silver_http_calls WHERE {where}",
        args,
    )
    stops = warehouse.query(
        f"SELECT stop_reason, count(*) AS n FROM silver_runs WHERE mode = 'live' AND {where}"
        " GROUP BY ALL ORDER BY ALL",
        args,
    )
    guards = warehouse.query(
        f"SELECT guardrail, count(*) AS n, count(*) FILTER (verdict = 'block') AS blocked"
        f" FROM silver_guardrails WHERE {where} GROUP BY ALL ORDER BY ALL",
        args,
    )
    checked = lines["checked_lines"]
    return Kpis(
        **runs,
        **lines,
        silent_error_rate=lines["silent_errors"] / checked if checked else None,
        tool_failure_rate={t["tool"]: t["rate"] for t in tools},
        connector_retry_rate=http["rate"],
        stop_reasons={s["stop_reason"]: s["n"] for s in stops},
        guardrail_triggers={g["guardrail"]: g["n"] for g in guards},
        unauthorised_writes=sum(g["blocked"] for g in guards),
    )


_GROUPS = {
    "scenario": "scenario",
    "tenant": "tenant_id",
    "model": "model",
    "day": "CAST(started_at AT TIME ZONE 'UTC' AS DATE)",
}


def cost_by(
    warehouse: Warehouse,
    groups: tuple[str, ...],
    *,
    tenant_id: str | None = None,
    since: datetime | None = None,
) -> list[dict[str, Any]]:
    """Spend by scenario, tenant, model or day, dearest first."""
    if unknown := set(groups) - _GROUPS.keys():
        raise ValueError(f"cannot group by {', '.join(sorted(unknown))}: use {', '.join(_GROUPS)}")
    where, args = _window(tenant_id, since, None)
    columns = ", ".join(f"{_GROUPS[g]} AS {g}" for g in groups)
    return warehouse.query(
        f"SELECT {columns + ',' if columns else ''} count(*) AS runs,"
        " sum(cost_cents) AS cost_cents, (sum(cost_cents) / count(*))::DECIMAL(18, 6) AS per_run,"
        " sum(input_tokens)::BIGINT AS input_tokens, sum(output_tokens)::BIGINT AS output_tokens"
        f" FROM silver_runs WHERE {where} {'GROUP BY ALL' if columns else ''}"
        " ORDER BY cost_cents DESC, runs DESC",
        args,
    )


def unfired_rules(warehouse: Warehouse, known: Mapping[str, str]) -> dict[str, str]:
    """Rules that never decided a line. Each is dead policy or a bug in its condition."""
    fired = {
        str(r["rule"]).split()[0] for r in warehouse.query("SELECT DISTINCT rule FROM gold_rules")
    }
    return {rule: text for rule, text in known.items() if rule not in fired}


# --- Alerts ------------------------------------------------------------------------------


class Alert(BaseModel):
    name: str
    severity: Literal["critical", "high", "medium"]
    detail: str


def alerts(now: Kpis, baseline: Kpis | None = None) -> list[Alert]:
    """What somebody should be told. Mostly about how fast a number moved, not its size."""
    raised: list[Alert] = []

    def tell(name: str, severity: Literal["critical", "high", "medium"], detail: str) -> None:
        raised.append(Alert(name=name, severity=severity, detail=detail))

    if now.silent_errors:
        tell("silent_error", "critical", f"{now.silent_errors} confirmed lines were wrong")
    if now.unauthorised_writes:
        tell("unauthorised_write", "critical", f"{now.unauthorised_writes} attempts were refused")
    if stopped := now.stop_reasons.get("BUDGET_EXCEEDED"):
        tell("budget_exceeded", "high", f"{stopped} runs reached a spending limit")
    if (now.cycle_detection_rate or 0) > 0.01:
        tell("cycles", "medium", f"{now.cycle_detection_rate:.1%} of runs went round in circles")
    if baseline is None:
        return raised
    before, after = baseline.escalation_precision, now.escalation_precision
    if before and after is not None and after < before * 0.9:
        tell("escalation_precision", "high", f"{after:.0%}, from {before:.0%}")
    for tool, rate in now.tool_failure_rate.items():
        usual = max(baseline.tool_failure_rate.get(tool, 0.0), 0.01)
        if rate > 3 * usual:
            tell("tool_failures", "high", f"{tool} fails {rate:.0%} of the time, from {usual:.0%}")
    was, is_ = baseline.cost_per_run_cents, now.cost_per_run_cents
    if was and is_ and is_ > was * Decimal("1.5"):
        tell("cost_per_run", "medium", f"{is_:.4f}c a run, from {was:.4f}c")
    return raised


# --- For the terminal ------------------------------------------------------------------------


def _percent(value: float | None) -> str:
    return "not measured" if value is None else f"{value:.1%}"


def _number(value: float | Decimal | None, unit: str = "") -> str:
    return "—" if value is None else f"{value:,.4g}{unit}"


def render_kpis(now: Kpis, before: Kpis | None = None) -> str:
    def row(name: str, text: str, old: str | None = None) -> str:
        return f"  {name:<24}{text}" + (f"   (was {old})" if old is not None else "")

    def rate(name: str, field: str) -> str:
        old = _percent(getattr(before, field)) if before else None
        return row(name, _percent(getattr(now, field)), old)

    def number(name: str, field: str, unit: str = "") -> str:
        old = _number(getattr(before, field), unit) if before else None
        return row(name, _number(getattr(now, field), unit), old)

    checked = f"{now.silent_errors} wrong in {now.checked_lines} checked"
    silent = f"{_percent(now.silent_error_rate)} ({checked} of {now.unattended_lines} lines)"
    out = [
        f"{now.runs} runs",
        "",
        "outcome",
        # Always together, and always in this order.
        rate("auto_resolution_rate", "auto_resolution_rate"),
        row("silent_error_rate", silent),
        rate("escalation_rate", "escalation_rate"),
        rate("escalation_precision", "escalation_precision"),
        rate("escalation_recall", "escalation_recall"),
        rate("block_rate", "block_rate"),
        "",
        "behaviour",
        number("steps_per_run p50", "steps_p50"),
        number("steps_per_run p95", "steps_p95"),
        rate("connector_retry_rate", "connector_retry_rate"),
        rate("cycle_detection_rate", "cycle_detection_rate"),
        row("stop_reasons", ", ".join(f"{k} {v}" for k, v in now.stop_reasons.items()) or "—"),
    ]
    failing = {t: r for t, r in now.tool_failure_rate.items() if r}
    out.append(
        row("tool_failure_rate", ", ".join(f"{t} {r:.0%}" for t, r in failing.items()) or "none")
    )
    triggers = ", ".join(f"{g} {n}" for g, n in now.guardrail_triggers.items())
    out += [
        row("guardrail_triggers", triggers or "none"),
        "",
        "cost and speed",
        number("cost_per_run", "cost_per_run_cents", "c"),
        number("cost_per_run p95", "cost_per_run_cents_p95", "c"),
        number("tokens_per_run", "tokens_per_run"),
        rate("cached_token_share", "cached_token_share"),
        rate("cache_hit_rate", "response_cache_hit_rate"),
        rate("small_tier_share", "small_tier_share"),
        number("run_latency p50", "latency_ms_p50", "ms"),
        number("run_latency p95", "latency_ms_p95", "ms"),
        number("run_latency p99", "latency_ms_p99", "ms"),
    ]
    return "\n".join(out)
