"""Order against confirmation: match, resolve, measure, decide. No model anywhere.

A pure function from facts to decisions, so every scenario's outcome can be worked
out by hand and checked.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from foreman.connectors.resolver import (
    resolve_contract_ref,
    resolve_promised_date,
    resolve_received_quantity,
    resolve_unit_price,
)
from foreman.models.agent_state import AgentState, LineState, LineStatus
from foreman.models.decisions import Outcome, SourceConflict, Variance
from foreman.models.procurement import (
    ConfirmedLine,
    GoodsReceipt,
    OrderLine,
    OrderStatus,
    PurchaseOrder,
    ReceiptLine,
    SupplierConfirmation,
    SupplierStatus,
)
from foreman.rules.decision_tables import PolicyDocument
from foreman.rules.engine import LineFacts, decide
from foreman.rules.matching import line_variance, two_way_match

__all__ = ["reconcile", "unreadable_document", "verify_against_document"]

#: A figure with a question mark or a lost character behind it cannot be read, so it is not
#: one. ``*+`` never gives digits back: "0.2?" must not turn into a 0.
_NUMBER = re.compile(
    r"(?<![\w-])\d[\d.,\u00a0]*+(?![\w?\ufffd-])|(?<=[£$€])\d[\d.,]*+(?![?\ufffd])"
)
_DATES = (
    (re.compile(r"\b\d{4}-\d{2}-\d{2}\b"), "%Y-%m-%d"),
    (re.compile(r"\b\d{2}/\d{2}/\d{4}\b"), "%d/%m/%Y"),
    (re.compile(r"\b\d{2}\.\d{2}\.\d{4}\b"), "%d.%m.%Y"),
    (re.compile(r"\b\d{1,2} [A-Z][a-z]{2} \d{4}\b"), "%d %b %Y"),
    (re.compile(r"\b\d{1,2} [A-Z][a-z]{3,8} \d{4}\b"), "%d %B %Y"),
)


def _numbers(text: str) -> set[Decimal]:
    """Every figure in the text, read both ways round: 1,234.56 and 1.234,56."""
    found: set[Decimal] = set()
    for token in _NUMBER.findall(text):
        token = token.strip(".,\u00a0").replace("\u00a0", "")
        for reading in (token.replace(",", ""), token.replace(".", "").replace(",", ".")):
            try:
                found.add(Decimal(reading))
            except InvalidOperation:
                continue
    return found


def _dates(text: str) -> set[date]:
    found: set[date] = set()
    for pattern, layout in _DATES:
        for token in pattern.findall(text):
            try:
                found.add(datetime.strptime(token, layout).date())
            except ValueError:
                continue
    return found


def verify_against_document(
    document: str, lines: Sequence[ConfirmedLine]
) -> tuple[list[ConfirmedLine], dict[int, list[str]]]:
    """Look for every extracted figure in the document it came from.

    A model that invents a price is usually confident about it, so its own confidence
    is no protection. A figure that is not on the page, or not readable there, drops the
    line below the threshold, whatever the model claimed. Returns the lines and what was
    missing.
    """
    numbers, dates, folded = _numbers(document), _dates(document), document.casefold()
    checked: list[ConfirmedLine] = []
    missing: dict[int, list[str]] = {}
    for index, line in enumerate(lines):
        absent = [
            f"{name} {value} is not in the document"
            for name, value, present in (
                ("part", line.sku, line.sku is None or line.sku.casefold() in folded),
                ("quantity", line.confirmed_quantity, Decimal(line.confirmed_quantity) in numbers),
                ("price", line.unit_price, line.unit_price in numbers),
                (
                    "date",
                    line.promised_date,
                    line.promised_date is None or line.promised_date in dates,
                ),
                (
                    "date",
                    line.remainder_date,
                    line.remainder_date is None or line.remainder_date in dates,
                ),
            )
            if not present
        ]
        if absent:
            missing[index] = absent
            line = line.model_copy(
                update={"extraction_confidence": min(line.extraction_confidence, 0.5)}
            )
        checked.append(line)
    return checked, missing


def _settle(line: LineState, facts: LineFacts, policy: PolicyDocument) -> LineState:
    decision = decide(facts, policy)
    line.outcome = decision.outcome
    line.primary_rule = decision.primary
    line.rules_fired = list(decision.fired)
    line.explanation = decision.explanation
    line.follow_ups = list(decision.follow_ups)
    if decision.outcome is Outcome.BLOCK:
        line.status = LineStatus.BLOCKED
        line.summary = decision.explanation
    return line


def _ordered(line: OrderLine) -> dict[str, object]:
    return {
        "line_id": line.line_id,
        "sku": line.sku,
        "ordered_quantity": line.quantity,
        "ordered_price": line.unit_price,
        "ordered_date": line.promised_date.isoformat(),
    }


def _confirmed(line: ConfirmedLine, promised: date | None) -> dict[str, object]:
    return {
        "confirmed_quantity": line.confirmed_quantity,
        "confirmed_price": line.unit_price,
        "confirmed_date": promised.isoformat() if promised else None,
        "remainder_date": line.remainder_date.isoformat() if line.remainder_date else None,
        "confidence": line.extraction_confidence,
        "source_region": line.source_region,
    }


def _receipt(state: AgentState) -> GoodsReceipt | None:
    if not state.received:
        return None
    return GoodsReceipt(
        receipt_id="summary",
        po_number=state.po_number,
        received_at=state.started_at,
        lines=tuple(
            ReceiptLine(line_id=line, received_quantity=n) for line, n in state.received.items()
        ),
    )


def reconcile(state: AgentState, policy: PolicyDocument) -> None:
    """Fill in a decision for every line. Lines that are already settled keep theirs."""
    order, confirmation = state.purchase_order, state.confirmation
    if order is None or confirmation is None:
        raise ValueError("reconcile needs an order and a confirmation")
    settled = {k: v for k, v in state.line_states.items() if v.status.is_terminal}
    shared = _shared_facts(state, order, confirmation)
    receipt = _receipt(state)
    conflicts: list[SourceConflict] = []
    variances: list[Variance] = []
    lines: dict[str, LineState] = {}

    contract = state.supplier and resolve_contract_ref(state.supplier, order)
    if contract:
        conflicts += contract.conflicts

    match = two_way_match(order.lines, confirmation.lines)
    paired = {pair.ordered.line_id: pair.confirmed for pair in match.pairs}
    for ordered in order.lines:
        confirmed = paired.get(ordered.line_id)
        if confirmed is None:
            line = LineState.model_validate(_ordered(ordered))
            lines[line.line_id] = _settle(
                line,
                LineFacts(on_confirmation=False, ordered_quantity=ordered.quantity, **shared),
                policy,
            )
            continue
        entity = f"{order.po_number}/{ordered.line_id}"
        shipped = [s for s in state.shipments if s.sku == ordered.sku]
        price = resolve_unit_price(entity, ordered.unit_price, state.list_prices.get(ordered.sku))
        promised = resolve_promised_date(entity, confirmed.promised_date, shipped)
        booked = resolve_received_quantity(entity, receipt, shipped, ordered.line_id)
        found = [*price.conflicts, *promised.conflicts, *booked.conflicts]
        conflicts += found
        variance = line_variance(ordered, confirmed, promised=promised.value)
        variances.append(variance)
        remainder = confirmed.remainder_date
        line = LineState.model_validate(
            {
                **_ordered(ordered),
                **_confirmed(confirmed, promised.value),
                "evidence": [
                    f"{c.field}: {c.authority} says {c.authority_value}, "
                    f"{c.other} says {c.other_value}"
                    for c in found
                ],
            }
        )
        lines[line.line_id] = _settle(
            line,
            LineFacts(
                price_variance=variance.price_variance,
                line_value=confirmed.line_value,
                confirmed_quantity=confirmed.confirmed_quantity,
                ordered_quantity=ordered.quantity,
                is_short=0 < confirmed.confirmed_quantity < ordered.quantity,
                remainder_date_known=remainder is not None,
                remainder_slip_days=(remainder - ordered.promised_date).days if remainder else 0,
                date_known=promised.value is not None,
                slip_days=variance.slip_days or 0,
                price_sources_agree=not price.conflicts,
                receipt_sources_agree=not booked.conflicts,
                confidence=Decimal(str(confirmed.extraction_confidence)),
                **shared,
            ),
            policy,
        )
    for number, extra in enumerate(match.unordered, start=1):
        line = LineState.model_validate(
            {
                "line_id": f"EXTRA-{number}",
                "sku": extra.sku or extra.description[:64],
                "on_order": False,
                **_confirmed(extra, extra.promised_date),
            }
        )
        lines[line.line_id] = _settle(
            line, LineFacts(on_order=False, line_value=extra.line_value, **shared), policy
        )
    state.line_states = lines | settled
    state.conflicts, state.variances = conflicts, variances
    state.policy_version = policy.version


def _shared_facts(
    state: AgentState, order: PurchaseOrder, confirmation: SupplierConfirmation
) -> dict[str, Any]:
    supplier = state.supplier
    return {
        "contract_known": supplier is not None and supplier.contract_ref is not None,
        "supplier_active": supplier is not None and supplier.status is SupplierStatus.ACTIVE,
        "currency_matches": confirmation.currency == order.currency,
        "order_open": order.status is OrderStatus.OPEN,
    }


def unreadable_document(state: AgentState, policy: PolicyDocument, reason: str) -> None:
    """No model could read the document, so every ordered line goes to a person."""
    if state.purchase_order is None:
        raise ValueError("an order is needed to know which lines to send")
    facts = LineFacts(confidence=Decimal(0))
    decision = decide(facts, policy, only={"confidence"})
    for ordered in state.purchase_order.lines:
        line = LineState.model_validate({**_ordered(ordered), "confidence": 0.0})
        line.outcome, line.primary_rule = decision.outcome, decision.primary
        line.rules_fired, line.explanation = list(decision.fired), decision.explanation
        line.evidence = [reason]
        state.line_states[line.line_id] = line
    state.policy_version = policy.version
