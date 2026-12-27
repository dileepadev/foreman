"""Run on real inputs, write nothing, and compare with what the team did.

One row of the comparison is the reason this exists: the agent would have confirmed a
line that a person did not. That is a silent error, found before it could happen. One
of them is enough to stop a deployment.

See ``docs/evaluation.md`` section 6.
"""

from __future__ import annotations

import tomllib
from collections import Counter
from collections.abc import Iterable, Sequence
from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from foreman.bootstrap import Foreman
from foreman.core.types import Money
from foreman.models.agent_state import AgentState, LineState, LineStatus
from foreman.models.tenancy import Principal
from foreman.runtime.protocol import RunRequest

__all__ = [
    "HISTORY",
    "Compared",
    "HumanAction",
    "ShadowReport",
    "Verdict",
    "compare",
    "load_history",
    "shadow",
]

HISTORY = Path(__file__).parents[1] / "scenarios" / "history.toml"


class HumanAction(BaseModel):
    """What a person did with one line, from the team's own records."""

    model_config = ConfigDict(frozen=True)

    po_number: str
    confirmation_id: str
    line_id: str
    action: Literal["confirmed", "queried", "rejected"]
    quantity: int | None = None
    unit_price: Money | None = None


class Verdict(StrEnum):
    AGREE_CONFIRM = "agree, confirm"
    AGREE_ESCALATE = "agree, escalate"
    #: Costs a buyer two minutes. A threshold can be raised.
    OVER_CAUTIOUS = "agent escalates, human confirmed"
    #: What shadow mode is for.
    SILENT_ERROR = "agent confirms, human did not"
    BLOCKED = "agent blocked, human proceeded"


class Compared(BaseModel):
    po_number: str
    line_id: str
    verdict: Verdict
    agent: str
    human: str
    rule: str = ""


class ShadowReport(BaseModel):
    lines: list[Compared] = Field(default_factory=list)
    runs: int = 0
    #: Writes that would have been made. The ERP received none of them.
    suppressed: int = 0

    @property
    def counts(self) -> dict[Verdict, int]:
        found = Counter(x.verdict for x in self.lines)
        return {v: found[v] for v in Verdict}

    @property
    def agreement(self) -> float:
        agreed = self.counts[Verdict.AGREE_CONFIRM] + self.counts[Verdict.AGREE_ESCALATE]
        return agreed / len(self.lines) if self.lines else 0.0

    @property
    def may_deploy(self) -> bool:
        """Not one line confirmed that a person held back."""
        return bool(self.lines) and not self.counts[Verdict.SILENT_ERROR]

    def render(self) -> str:
        meaning = {
            Verdict.AGREE_CONFIRM: "a candidate for automation",
            Verdict.AGREE_ESCALATE: "correctly cautious",
            Verdict.OVER_CAUTIOUS: "a threshold could be raised",
            Verdict.SILENT_ERROR: "BLOCKER, this would have been a silent error",
            Verdict.BLOCKED: "something is missing: a contract, or access to it",
        }
        out = [
            f"{self.runs} runs, {len(self.lines)} lines, {self.agreement:.0%} agreement with the"
            f" team. {self.suppressed} writes were suppressed.",
            "",
        ]
        out += [f"  {n:>4}  {v:<34}{meaning[v]}" for v, n in self.counts.items()]
        apart = [x for x in self.lines if not x.verdict.startswith("agree")]
        if apart:
            out.append("")
        out += [
            f"  {x.po_number} {x.line_id}: agent {x.agent}, team {x.human}"
            + (f" ({x.rule})" if x.rule else "")
            for x in apart
        ]
        out += [
            "",
            "Ready to act on its own." if self.may_deploy else "Not ready to act on its own.",
        ]
        return "\n".join(out)


def _terms(quantity: int | None, price: object) -> str:
    return f" {quantity} @ {price}" if quantity is not None and price is not None else ""


def compare(line: LineState, human: HumanAction) -> Compared:
    # Nothing was written, so the summary of the line is what it would have confirmed.
    agent_terms = (line.confirmed_quantity, line.confirmed_price)
    if line.status.is_written:
        same = human.action == "confirmed" and agent_terms == (human.quantity, human.unit_price)
        verdict = Verdict.AGREE_CONFIRM if same else Verdict.SILENT_ERROR
    elif human.action != "confirmed":
        verdict = Verdict.AGREE_ESCALATE
    elif line.status is LineStatus.BLOCKED:
        verdict = Verdict.BLOCKED
    else:
        verdict = Verdict.OVER_CAUTIOUS
    blocked = "blocks" if line.status is LineStatus.BLOCKED else "escalates"
    return Compared(
        po_number=human.po_number,
        line_id=line.line_id,
        verdict=verdict,
        agent=f"confirms{_terms(*agent_terms)}" if line.status.is_written else blocked,
        human=human.action + _terms(human.quantity, human.unit_price),
        rule=line.primary_rule.label if line.primary_rule else "",
    )


async def shadow(
    app: Foreman, history: Sequence[HumanAction], caller: Principal
) -> tuple[ShadowReport, list[AgentState]]:
    """Put past documents through the agent again, with nowhere for it to write."""
    side = app.shadow()
    report, states = ShadowReport(), list[AgentState]()
    for po_number, document in dict.fromkeys((h.po_number, h.confirmation_id) for h in history):
        handle = await side.runtime.start(
            RunRequest(po_number=po_number, confirmation_id=document, caller=caller)
        )
        state = await side.runtime.state(handle.run_id)
        states.append(state)
        report.runs += 1
        for human in _about(history, po_number, document):
            line = state.line_states.get(human.line_id)
            if line is not None:
                report.lines.append(compare(line, human))
    report.suppressed = len(side.erp.suppressed)
    return report, states


def _about(history: Iterable[HumanAction], po_number: str, document: str) -> list[HumanAction]:
    return [h for h in history if (h.po_number, h.confirmation_id) == (po_number, document)]


def load_history(path: Path = HISTORY) -> list[HumanAction]:
    rows = tomllib.loads(path.read_text(encoding="utf-8")).get("action", [])
    return [HumanAction.model_validate(row) for row in rows]
