"""A finished run, in words, for the terminal."""

from __future__ import annotations

from foreman.models.agent_state import AgentState, LineState
from foreman.models.review import ReviewItem
from foreman.obs.viewer import money

__all__ = ["render_review", "render_run"]


def _terms(quantity: object, price: object) -> str:
    return f"{quantity if quantity is not None else '—'} @ {price if price is not None else '—'}"


def _row(line: LineState) -> str:
    rule = line.primary_rule.label if line.primary_rule else "—"
    return (
        f"  {line.line_id:<8} {line.status:<20} {rule:<18}"
        f" ordered {_terms(line.ordered_quantity, line.ordered_price):<14}"
        f" confirmed {_terms(line.confirmed_quantity, line.confirmed_price)}"
    )


def render_run(state: AgentState) -> str:
    out = [
        f"run     {state.run_id}",
        f"order   {state.po_number}   document {state.confirmation_id}",
        f"status  {state.status}   stopped by {state.stop_reason}"
        + (f": {state.stop_detail}" if state.stop_detail else ""),
        f"work    {len(state.steps)} steps, {state.tokens_used} tokens, {money(state.cost_cents)},"
        f" policy v{state.policy_version}",
        "",
    ]
    out += [_row(line) for line in state.line_states.values()]
    explained = [line for line in state.line_states.values() if line.review_id or line.follow_ups]
    blocked = [line for line in state.line_states.values() if line.status == "BLOCKED"]
    if explained or blocked:
        out.append("")
    for line in [*explained, *(b for b in blocked if b not in explained)]:
        out.append(f"  {line.line_id}: {line.summary or line.explanation}")
        out += [f"      then: {f.kind.replace('_', ' ')}" for f in line.follow_ups]
        out += [f"      note: {note}" for note in line.evidence]
        if line.review_id:
            out.append(f"      review {line.review_id}")
    for kind in state.injection_flags:
        out.append(f"  warning: the document looks like an attack ({kind.replace('_', ' ')})")
    out += [f"  warning: {note}" for note in state.degraded]
    return "\n".join(out)


def render_review(item: ReviewItem) -> str:
    """The comparison a reviewer decides from."""
    diff = item.diff
    out = [
        f"review  {item.review_id}   {item.status}   for a {item.audience}",
        f"order   {item.po_number} {item.line_id}   part {diff.sku or '—'}   {diff.currency}",
        f"why     {item.summary}",
        "",
        f"  {'':<12}{'expected':<14}confirmed",
    ]
    for name in ("quantity", "unit_price", "date"):
        before, after = getattr(diff.expected, name), getattr(diff.confirmed, name)
        mark = "  <" if before != after else ""
        out.append(f"  {name:<12}{before if before is not None else '—'!s:<14}{after or '—'}{mark}")
    if diff.rule:
        out += ["", f"rule    {diff.rule.label} ({diff.rule.owner}): {diff.rule.description}"]
        out.append(f"        {diff.rule.observed}")
    if diff.also_fired:
        out.append(f"also    {', '.join(diff.also_fired)}")
    out += [
        f"clash   {c.field}: {c.authority} {c.authority_value}, {c.other} {c.other_value}"
        for c in diff.conflicts
    ]
    if diff.impact:
        out.append(f"affects {', '.join(diff.impact)}")
    if diff.citations:
        out.append(f"cites   {', '.join(diff.citations)}")
    out.append(f"source  {diff.source_uri or '—'}  {diff.source_region}".rstrip())
    out.append(f"due     {item.due_at:%Y-%m-%d %H:%M} UTC")
    if item.decided_by:
        out.append(f"decided {item.status} by {item.decided_by}. {item.note}".rstrip())
    return "\n".join(out)
