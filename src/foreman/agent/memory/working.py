"""Working state, projected into the few facts a step needs.

The window is a view of the state and never the state itself. That is what makes
it safe to compress: the record is somewhere else, whole.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from typing import Any

from foreman.models.agent_state import AgentState, LineState, LineStatus

__all__ = ["look_up_first", "project_line", "project_state", "protected_facts"]


def _side(quantity: int | None, price: Any, date: str | None) -> dict[str, Any]:
    return {"quantity": quantity, "unit_price": price, "date": date}


def look_up_first(state: AgentState, line: LineState) -> list[str]:
    """What a person will ask about this line, and nobody has looked up yet.

    Worked out here and not left to the model. A small one either forgets to look, or looks
    again and again because it cannot tell that it already did. A lookup that found nothing,
    or that failed, was still made.
    """
    if not (line.outcome and line.outcome.needs_human):
        return []
    disputed = {rule.table for rule in line.rules_fired if rule.outcome.needs_human}
    made = [call for step in state.steps for call in step.calls]
    tools = []
    if "price" in disputed and all(call.name != "search_contracts" for call in made):
        tools.append("search_contracts")
    late = line.confirmed_date and line.ordered_date and line.confirmed_date > line.ordered_date
    if "date" in disputed and late:
        asked = {call.arguments.get("sku") for call in made if call.name == "assess_impact"}
        if line.sku not in asked:
            tools.append("assess_impact")
    return tools


def project_line(line: LineState, first: Sequence[str] = ()) -> dict[str, Any]:
    """The fields that decide what to do with a pending line."""
    facts: dict[str, Any] = {
        "line_id": line.line_id,
        "sku": line.sku,
        "status": line.status,
        "decision": line.outcome,
        "why": line.explanation,
        "ordered": _side(line.ordered_quantity, line.ordered_price, line.ordered_date),
        "confirmed": _side(line.confirmed_quantity, line.confirmed_price, line.confirmed_date),
    }
    if first:
        facts["look_up_first"] = list(first)
    if line.remainder_date:
        facts["remainder_date"] = line.remainder_date
    if line.follow_ups:
        facts["follow_ups"] = [f.kind for f in line.follow_ups]
    if line.evidence:
        facts["notes"] = line.evidence
    return facts


def protected_facts(state: AgentState) -> dict[str, Any]:
    """What stays word for word under any budget pressure.

    Rules that fired, writes that happened and conflicts nobody settled are what an
    auditor asks about. If they do not fit, the run goes to a person.
    """
    return {
        "rules_fired": sorted(
            {line.primary_rule.label for line in state.line_states.values() if line.primary_rule}
        ),
        "writes": [
            {
                "line_id": line.line_id,
                "reference": line.confirmation_no or line.review_id,
                "key": line.idempotency_key,
            }
            for line in state.line_states.values()
            # A question put to a person is a write as well.
            if line.status.is_written or line.review_id
        ],
        "conflicts": [c.model_dump(mode="json") for c in state.conflicts],
    }


def project_state(
    state: AgentState, *, detail_resolved: bool = True, at_most: int | None = None
) -> dict[str, Any]:
    """The state a model sees.

    When space is short, resolved lines shrink to a count, and then only the first
    ``at_most`` pending lines are shown. The rest wait for a later step.
    """
    pending = state.pending_lines
    shown = pending[:at_most]
    view: dict[str, Any] = {
        "po_number": state.po_number,
        "supplier_id": state.supplier.supplier_id if state.supplier else None,
        "currency": state.purchase_order.currency if state.purchase_order else None,
        "pending": [project_line(line, look_up_first(state, line)) for line in shown],
    }
    if len(shown) < len(pending):
        view["more_pending"] = len(pending) - len(shown)
    resolved = [line for line in state.line_states.values() if line.status.is_terminal]
    if resolved and detail_resolved:
        view["resolved"] = [
            {"line_id": line.line_id, "status": line.status, "rule": _rule(line)}
            for line in resolved
        ]
    elif resolved:
        counts = Counter(LineStatus(line.status).value for line in resolved)
        view["resolved_counts"] = dict(sorted(counts.items()))
    if state.impact:
        view["impact"] = state.impact
    if state.citations:
        view["citations"] = state.citations
    if state.episodic_note:
        view["history"] = state.episodic_note
    return view


def _rule(line: LineState) -> str | None:
    return line.primary_rule.label if line.primary_rule else None
