"""Propose, check against explicit criteria, revise once, then act.

It costs a second call on every step. It is worth that where a critic is more reliable
than whoever wrote the first answer, and the default runtime uses the same idea in one
place only: a document that was hard to read is read twice.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from foreman.agent.prompts import prompt
from foreman.core.errors import BudgetExceeded, ForemanError
from foreman.core.jsonsafe import dumps
from foreman.models.agent_state import AgentState, ToolCall
from foreman.obs.tracing import SpanKind
from foreman.providers.base import Message, StepKind
from foreman.runtime.patterns.base import carry_out, check_limits, propose
from foreman.runtime.steps import Steps

__all__ = ["Critique", "Reflect"]


class Critique(BaseModel):
    model_config = ConfigDict(extra="forbid")

    good_enough: bool
    problems: list[str] = Field(default_factory=list, max_length=20)


class Reflect:
    name = "reflect"

    async def turn(self, steps: Steps, state: AgentState) -> None:
        check_limits(state)
        before = state.tokens_used
        with steps.deps.tracer.span(SpanKind.AGENT_STEP, "turn", step=len(state.steps) + 1) as span:
            response = await propose(steps, state, span)
            critique = await self._check(steps, state, response.tool_calls)
            span.set(problems=len(critique.problems) if critique else None)
            if critique and not critique.good_enough:
                # Once. A critic that is never satisfied would otherwise never stop.
                problems = "\n".join(f"- {p}" for p in critique.problems)
                note = Message(
                    role="user",
                    content=f"PROPOSED\n{_shown(response.tool_calls)}\n\nPROBLEMS\n{problems}\n\n"
                    "Propose the calls again with these problems put right.",
                )
                response = await propose(steps, state, span, [note])
            await carry_out(
                steps,
                state,
                response.tool_calls,
                reasoning=response.content,
                tokens=state.tokens_used - before,
            )

    async def _check(
        self, steps: Steps, state: AgentState, calls: list[ToolCall]
    ) -> Critique | None:
        window = steps.perceive(state)
        content = f"{window.messages[-1].content}\n\nPROPOSED\n{_shown(calls)}"
        try:
            return await steps.structured(
                state, StepKind.CHECK, prompt("check"), content, Critique, sensitive=False
            )
        except BudgetExceeded:
            raise
        except ForemanError:
            # No opinion. Dispatch checks what matters whether or not there was one.
            return None


def _shown(calls: list[ToolCall]) -> str:
    return dumps([{"tool": c.name, "arguments": c.arguments} for c in calls])
