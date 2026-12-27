"""A small model sorts the lines, code settles the simple ones, and the rest get the loop.

The model's word is not enough to skip it: a line also has to be one the rules have
already decided to confirm. So the worst a wrong label does is cost a model call.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from foreman.agent.prompts import prompt
from foreman.core.errors import BudgetExceeded, ForemanError
from foreman.models.agent_state import AgentState, LineState, ToolCall
from foreman.obs.tracing import SpanKind
from foreman.providers.base import StepKind
from foreman.runtime.patterns.base import carry_out, check_limits
from foreman.runtime.patterns.react import ReAct
from foreman.runtime.steps import CONFIRM, Steps

__all__ = ["Route", "Triage"]


class Triage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: Lines that can be carried out as decided, with nothing to explain to anybody.
    routine: list[str] = Field(default_factory=list, max_length=500)


class Route:
    name = "route"

    def __init__(self) -> None:
        self._otherwise = ReAct()

    async def turn(self, steps: Steps, state: AgentState) -> None:
        check_limits(state)
        if state.model_calls.get(StepKind.TRIAGE):
            await self._otherwise.turn(steps, state)
            return
        before = state.tokens_used
        with steps.deps.tracer.span(SpanKind.AGENT_STEP, "turn", step=len(state.steps) + 1) as span:
            chosen = await self._triage(steps, state)
            simple = [x for x in state.pending_lines if x.line_id in chosen and _is_decided(x)]
            span.set(routine=len(simple), judgement=len(state.pending_lines) - len(simple))
            if simple:
                await carry_out(
                    steps,
                    state,
                    [_confirm(state, line) for line in simple],
                    reasoning=f"{len(simple)} routine lines",
                    tokens=state.tokens_used - before,
                )

    async def _triage(self, steps: Steps, state: AgentState) -> set[str]:
        window = steps.perceive(state)
        try:
            found = await steps.structured(
                state,
                StepKind.TRIAGE,
                prompt("triage"),
                window.messages[-1].content,
                Triage,
                sensitive=False,
            )
        except BudgetExceeded:
            raise
        except ForemanError:
            # Counted as asked, so the next turn goes to the loop and not back here.
            state.model_calls.setdefault(StepKind.TRIAGE, 1)
            return set()
        return set(found.routine)


def _is_decided(line: LineState) -> bool:
    return (
        line.outcome is not None
        and not line.outcome.needs_human
        and line.confirmed_quantity is not None
        and line.confirmed_price is not None
    )


def _confirm(state: AgentState, line: LineState) -> ToolCall:
    return ToolCall(
        call_id=f"routine-{line.line_id}",
        name=CONFIRM,
        arguments={
            "po_number": state.po_number,
            "line_id": line.line_id,
            "confirmed_quantity": line.confirmed_quantity,
            "confirmed_unit_price": str(line.confirmed_price),
        },
    )
