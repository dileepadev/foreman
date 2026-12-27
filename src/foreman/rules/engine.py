"""Evaluates decision tables and says which rule fired.

A boolean is not an answer a reviewer can use. Every evaluation returns the rule,
its version and the values it looked at, whether the line was confirmed or not.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from decimal import Decimal

from pydantic import BaseModel, ConfigDict

from foreman.models.decisions import FollowUp, Outcome, RuleRef
from foreman.rules.decision_tables import CompiledRule, DecisionTable, PolicyDocument

__all__ = ["Decision", "LineFacts", "decide", "evaluate_table"]

Value = Decimal | int | bool | str


class LineFacts(BaseModel):
    """Everything the tables may look at for one line. Computed, never model-supplied."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    price_variance: Decimal = Decimal(0)
    line_value: Decimal = Decimal(0)
    confirmed_quantity: int = 0
    ordered_quantity: int = 0
    is_short: bool = False
    remainder_date_known: bool = False
    remainder_slip_days: int = 0
    date_known: bool = False
    slip_days: int = 0
    on_order: bool = True
    on_confirmation: bool = True
    price_sources_agree: bool = True
    receipt_sources_agree: bool = True
    confidence: Decimal = Decimal(1)
    contract_known: bool = True
    supplier_active: bool = True
    currency_matches: bool = True
    order_open: bool = True


class Decision(BaseModel):
    """What to do with a line, and the evidence for it."""

    model_config = ConfigDict(frozen=True)

    outcome: Outcome
    primary: RuleRef
    fired: tuple[RuleRef, ...]
    follow_ups: tuple[FollowUp, ...] = ()

    @property
    def explanation(self) -> str:
        reasons = [r for r in self.fired if r.outcome is self.outcome and r != self.primary]
        if self.outcome is Outcome.AUTO_CONFIRM:
            reasons = []  # Every table agreed, so naming them all says nothing.
        extra = f" Also: {', '.join(r.label for r in reasons)}." if reasons else ""
        return (
            f"{self.primary.label} → {self.outcome}: {self.primary.description} "
            f"({self.primary.observed}){extra}"
        )


def _render(value: Value) -> str:
    if isinstance(value, Decimal):
        return format(value.normalize(), "f") if value else "0"
    return str(value)


def _reference(
    rule: CompiledRule, table: DecisionTable, facts: Mapping[str, Value], policy_version: int
) -> RuleRef:
    observed = ", ".join(f"{name}={_render(facts[name])}" for name in table.inputs)
    return RuleRef(
        rule_id=rule.rule_id,
        version=rule.version,
        table=table.name,
        outcome=rule.outcome,
        owner=rule.owner,
        description=rule.description,
        observed=observed,
        policy_version=policy_version,
    )


def evaluate_table(
    table: DecisionTable, facts: Mapping[str, Value], policy_version: int
) -> tuple[RuleRef, str | None]:
    """The rule that fired, plus any follow-up it asks for.

    Two things should never happen, and both fail towards a person if they do:
    no rule matching, and several matching with different outcomes.
    """
    matched = [rule for rule in table.rules if rule.predicate(facts)]
    if not matched:
        gap = RuleRef(
            rule_id=f"{table.name.upper()}_UNMATCHED",
            version=0,
            table=table.name,
            outcome=Outcome.ESCALATE_MANAGER,
            owner="Automation",
            description="No rule covers these values. The table has a gap.",
            observed=", ".join(f"{name}={_render(facts[name])}" for name in table.inputs),
            policy_version=policy_version,
        )
        return gap, None
    rule = max(matched, key=lambda r: r.outcome.severity)
    return _reference(rule, table, facts, policy_version), rule.follow_up


def decide(
    facts: LineFacts, policy: PolicyDocument, *, only: Collection[str] | None = None
) -> Decision:
    """Run every table. The most cautious outcome wins, and says so by name.

    When two tables are equally cautious, the table with the lower ``precedence``
    is named first, because that is the reason a reviewer wants to read first.

    ``only`` limits it to the tables whose facts are known. The final check before a
    write knows the price, the quantity and the amount, and nothing about the document.
    """
    values: dict[str, Value] = dict(facts)
    fired: list[tuple[int, RuleRef]] = []
    follow_ups: list[FollowUp] = []
    tables = tuple(t for t in policy.tables if only is None or t.name in only)
    if not (facts.on_order and facts.on_confirmation):
        # With only one side there is nothing to compare, so only these can speak.
        tables = tuple(t for t in tables if t.name in ("coverage", "preconditions"))
    for table in tables:
        reference, follow_up = evaluate_table(table, values, policy.version)
        fired.append((table.precedence, reference))
        if follow_up:
            follow_ups.append(FollowUp(kind=follow_up, detail=reference.description))
    fired.sort(key=lambda item: (-item[1].outcome.severity, item[0]))
    ordered = tuple(reference for _, reference in fired)
    primary = ordered[0]
    return Decision(
        outcome=primary.outcome,
        primary=primary,
        fired=ordered,
        follow_ups=tuple(follow_ups) if primary.outcome.permits_write else (),
    )
