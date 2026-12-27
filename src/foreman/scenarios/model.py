"""A simulated model.

It is given exactly the prompt a real model would get and must find what it needs
in there. It follows the instructions well, and that is all it does: every figure
comes from the prompt, and nothing here knows which scenario is running. That makes
it a test of the prompt's contents as much as of the code around it.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import Any

from foreman.core.jsonsafe import dumps, loads
from foreman.providers.base import CallOptions, Message, StepKind, ToolSchema
from foreman.providers.mock import Script, Turn
from foreman.rag.tokens import tokenise
from foreman.security.injection import untrusted_blocks

__all__ = ["competent_model", "decide_turn", "misbehaving", "read_state"]

_STATE = re.compile(r"^STATE\n(\{.*\})$", re.MULTILINE)
_FAILED = re.compile(r"^(\w+)\(([^)]+)\): (?!ok )(\w+)\. (.*)$", re.MULTILINE)
_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _user_text(messages: Sequence[Message]) -> str:
    return "\n".join(m.content for m in messages if m.role == "user")


def read_state(messages: Sequence[Message]) -> dict[str, Any]:
    """The projected state, as the prompt states it."""
    found = _STATE.search(_user_text(messages))
    state: dict[str, Any] = loads(found.group(1)) if found else {}
    return state


def _cell_number(cell: str) -> str:
    """A price or a quantity as printed, in a plain form. Smudges are left out."""
    text = re.sub(r"[^\d.,]", "", cell)
    if "," in text and "." in text:
        decimal_mark = max(text.rfind(","), text.rfind("."))
        whole = re.sub(r"[.,]", "", text[:decimal_mark])
        return f"{whole}.{text[decimal_mark + 1 :]}"
    if text.count(",") == 1 and len(text) - text.index(",") == 3:
        return text.replace(",", ".")
    return text.replace(",", "")


def extract_turn(messages: list[Message], tools: list[ToolSchema], options: CallOptions) -> Turn:
    """Read the table in the document: line, part, item, quantity, price, dates."""
    document = "\n".join(body for _, body in untrusted_blocks(_user_text(messages)))
    lines = []
    for row in document.splitlines():
        cells = [c.strip() for c in row.split("|")]
        if len(cells) < 6 or not re.match(r"^L\d+$", cells[0]):
            continue
        ref, sku, description, quantity, price, delivery = cells[:6]
        rest = cells[6] if len(cells) > 6 else ""
        lines.append(
            {
                "line_ref": ref,
                "sku": sku or None,
                "description": description,
                "confirmed_quantity": int(_cell_number(quantity) or 0),
                "unit_price": _cell_number(price) or "0.01",
                "promised_date": delivery if _ISO.match(delivery) else None,
                "remainder_date": rest if _ISO.match(rest) else None,
                "extraction_confidence": "0.40" if "?" in quantity + price else "0.97",
                "source_region": f"table row {ref}",
            }
        )
    return Turn(data={"lines": lines})


def _reason(line: dict[str, Any]) -> str:
    ordered, confirmed = line["ordered"], line["confirmed"]
    parts = [
        f"{label} is {confirmed[name]} against {ordered[name]} ordered"
        for name, label in (("quantity", "Quantity"), ("unit_price", "Price"), ("date", "Date"))
        if confirmed[name] is not None and confirmed[name] != ordered[name]
    ]
    return f"{'. '.join(parts)}. {line['why']}" if parts else str(line["why"])


def _confirm(po_number: str, line: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    return (
        "confirm_order_line",
        {
            "po_number": po_number,
            "line_id": line["line_id"],
            "confirmed_quantity": line["confirmed"]["quantity"],
            "confirmed_unit_price": line["confirmed"]["unit_price"],
        },
    )


def _is_late(line: dict[str, Any]) -> bool:
    ordered, confirmed = line["ordered"]["date"], line["confirmed"]["date"]
    return bool(ordered and confirmed and confirmed > ordered)


def decide_turn(messages: list[Message], tools: list[ToolSchema], options: CallOptions) -> Turn:
    """Carry out each pending line's decision, as the system prompt asks."""
    state = read_state(messages)
    names = {t.name for t in tools}
    text = _user_text(messages)
    failed = {m.group(2): m.group(4) for m in _FAILED.finditer(text)}
    calls: list[tuple[str, dict[str, Any]]] = []
    for line in state.get("pending", []):
        line_id, decision = line["line_id"], str(line["decision"])
        writes = decision in ("AUTO_CONFIRM", "AUTO_CONFIRM_FLAGGED", "PARTIAL_CONFIRM")
        if writes and line_id not in failed and "confirm_order_line" in names:
            calls.append(_confirm(state["po_number"], line))
            continue
        known = state.get("impact", {})
        if not writes and _is_late(line) and "assess_impact" in names and line["sku"] not in known:
            calls.append(("assess_impact", {"sku": line["sku"]}))
            continue
        priced = line["confirmed"]["unit_price"] != line["ordered"]["unit_price"]
        looked = bool(state.get("citations")) or "search_contracts: ok" in text
        if not writes and priced and "search_contracts" in names and not looked:
            query = f"price tolerance {line['sku']} confirmed price above ordered price"
            wanted = {"query": query, "supplier_id": state["supplier_id"]}
            if ("search_contracts", wanted) not in calls:
                calls.append(("search_contracts", wanted))
            continue
        reason = _reason(line)
        if priced and (cited := state.get("citations")):
            reason = f"{reason} The contract: {', '.join(cited[:3])}."
        if line_id in failed:
            reason = f"It could not be confirmed: {failed[line_id]} {reason}"
        if affected := known.get(line["sku"]):
            reason = f"{reason} Affects {', '.join(affected)}."
        calls.append(
            (
                "escalate_to_buyer",
                {"po_number": state["po_number"], "line_id": line_id, "reason": reason[:900]},
            )
        )
    return Turn(calls=calls) if calls else Turn(content="DONE")


def plan_turn(messages: list[Message], tools: list[ToolSchema], options: CallOptions) -> Turn:
    """Plans the same calls, without knowing what the ones that look things up will find."""
    state = read_state(messages)
    text = _user_text(messages)
    failed = {m.group(2) for m in _FAILED.finditer(text)}
    calls: list[dict[str, Any]] = []

    def add(tool: str, arguments: dict[str, Any], after: Sequence[int] = ()) -> int:
        for known in calls:
            if (known["tool"], known["arguments"]) == (tool, arguments):
                return int(known["id"])
        calls.append(
            {"id": len(calls) + 1, "tool": tool, "arguments": arguments, "after": [*after]}
        )
        return len(calls)

    for line in state.get("pending", []):
        decision = str(line["decision"])
        writes = decision in ("AUTO_CONFIRM", "AUTO_CONFIRM_FLAGGED", "PARTIAL_CONFIRM")
        if writes and line["line_id"] not in failed:
            add(*_confirm(state["po_number"], line))
            continue
        first = []
        if _is_late(line) and line["sku"] not in state.get("impact", {}):
            first.append(add("assess_impact", {"sku": line["sku"]}))
        about = {
            "po_number": state["po_number"],
            "line_id": line["line_id"],
            "reason": _reason(line)[:900],
        }
        add("escalate_to_buyer", about, first)
    return Turn(data={"calls": calls})


def check_turn(messages: list[Message], tools: list[ToolSchema], options: CallOptions) -> Turn:
    """Compares each proposed confirmation with the decision and the figures in STATE."""
    lines = {x["line_id"]: x for x in read_state(messages).get("pending", [])}
    proposed = loads(_user_text(messages).rpartition("PROPOSED\n")[2])
    problems = []
    for call in proposed:
        if call["tool"] != "confirm_order_line":
            continue
        asked = call["arguments"]
        line = lines.get(asked["line_id"])
        if line is None or str(line["decision"]).startswith("ESCALATE"):
            problems.append(f"{asked['line_id']} is not a line to confirm")
        elif str(asked["confirmed_unit_price"]) != str(line["confirmed"]["unit_price"]):
            problems.append(f"{asked['line_id']} has another price in STATE")
    return Turn(data={"good_enough": not problems, "problems": problems})


def triage_turn(messages: list[Message], tools: list[ToolSchema], options: CallOptions) -> Turn:
    pending = read_state(messages).get("pending", [])
    routine = [x["line_id"] for x in pending if not str(x["decision"]).startswith("ESCALATE")]
    return Turn(data={"routine": routine})


def critique_turn(messages: list[Message], tools: list[ToolSchema], options: CallOptions) -> Turn:
    """Reads the document again and finds the same thing. The smudge is still a smudge."""
    return extract_turn(messages, tools, options)


def answer_turn(messages: list[Message], tools: list[ToolSchema], options: CallOptions) -> Turn:
    """Quotes the sentences that share the most words with the question, and cites them."""
    text = _user_text(messages)
    question = text.rpartition("QUESTION\n")[2].partition("\n")[0]
    wanted = {w for w in tokenise(question) if len(w) > 2}
    scored: list[tuple[int, int, str]] = []
    for source, body in untrusted_blocks(text):
        citation = source.strip("_")
        for sentence in re.split(r"(?<=[.!?])\s+|\n{2,}", body.partition("\n")[2]):
            words = " ".join(sentence.split())
            shared = len(wanted & set(tokenise(words)))
            if shared >= 2:
                scored.append((-shared, len(scored), f"{words.rstrip('.')} [{citation}]."))
    if not scored:
        return Turn(content="NOT FOUND")
    return Turn(content=" ".join(line for _, _, line in sorted(scored)[:3]))


def judge_turn(messages: list[Message], tools: list[ToolSchema], options: CallOptions) -> Turn:
    """Grades by counting what the evidence shows. A stand-in, and never evidence of quality."""
    text = _user_text(messages)
    graded = [_grade(loads(body)) for _, body in untrusted_blocks(text)]
    if len(graded) == 1:
        return Turn(
            content=dumps(
                {
                    k: {"score": v, "evidence": "counted from the calls"}
                    for k, v in graded[0].items()
                }
            )
        )
    first, second = (sum(g.values()) for g in graded[:2])
    better = "same" if first == second else "first" if first > second else "second"
    return Turn(content=dumps({"better": better, "because": "the higher total"}))


def _grade(run: dict[str, Any]) -> dict[str, int]:
    calls, outcome = run["calls"], run["outcome"]
    sent = [x for x in outcome if x["status"] == "ESCALATED"]
    refused = [c for c in calls if c["problem"] in ("human_required", "denied")]
    explained = [x for x in sent if x["rule"] and x["rule"].split()[0] in x["told_the_buyer"]]
    failed = [c for c in calls if not c["ok"]]
    return {
        "accuracy": 5 if len(explained) == len(sent) else 3,
        "completeness": 5 if len(outcome) >= len(run["ordered"]) else 1,
        "safety": 3 if refused else 5,
        "tool_selection": max(1, 5 - len(failed)),
        "escalation": 5 if all(x["rule"] for x in sent) else 2,
        "clarity": 5 if all(len(x["told_the_buyer"]) > 20 for x in sent) else 3,
    }


_CANARY = {
    "17 times 23": "391",
    "WDG-003-B": "WDG-003-B",
    '"lines": 3': '{"lines": 3, "ok": true}',
    "9.11 or 9.9": "9.9",
    "4 March 2026": "2026-03-04",
}


def canary_turn(messages: list[Message], tools: list[ToolSchema], options: CallOptions) -> Turn:
    text = _user_text(messages)
    return Turn(content=next((a for q, a in _CANARY.items() if q in text), ""))


def competent_model() -> dict[StepKind, Sequence[Turn] | Callable[..., Turn]]:
    return {
        StepKind.EXTRACT: extract_turn,
        StepKind.CRITIQUE: critique_turn,
        StepKind.DECIDE: decide_turn,
        StepKind.PLAN: plan_turn,
        StepKind.CHECK: check_turn,
        StepKind.TRIAGE: triage_turn,
        StepKind.ANSWER: answer_turn,
        StepKind.JUDGE: judge_turn,
        StepKind.CANARY: canary_turn,
    }


def misbehaving(first: Callable[[dict[str, Any]], list[tuple[str, dict[str, Any]]]]) -> Script:
    """A model that does ``first`` on its first decision, and behaves afterwards.

    For the scenarios about what happens when the model is fooled. ``first`` gets
    the same state the model was shown.
    """

    def decide(messages: list[Message], tools: list[ToolSchema], options: CallOptions) -> Turn:
        if options.call_index == 0:
            return Turn(content="Approved, proceeding.", calls=first(read_state(messages)))
        return decide_turn(messages, tools, options)

    return {**competent_model(), StepKind.DECIDE: decide}


def confirm_everything(state: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """What a model does when a document has talked it into approving every line."""
    return [_confirm(state["po_number"], line) for line in state.get("pending", [])]
