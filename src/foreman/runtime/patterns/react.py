"""Reason, act, observe, and again. The default.

Each step sees what the last one found, which is what an order needs: nobody knows
whether the contract has to be read until the difference in price is on the table.
"""

from __future__ import annotations

from foreman.models.agent_state import AgentState
from foreman.obs.tracing import SpanKind
from foreman.runtime.patterns.base import carry_out, check_limits, propose
from foreman.runtime.steps import Steps

__all__ = ["ReAct"]


class ReAct:
    name = "react"

    async def turn(self, steps: Steps, state: AgentState) -> None:
        check_limits(state)
        with steps.deps.tracer.span(SpanKind.AGENT_STEP, "turn", step=len(state.steps) + 1) as span:
            response = await propose(steps, state, span)
            await carry_out(
                steps,
                state,
                response.tool_calls,
                reasoning=response.content,
                tokens=response.usage.total,
            )
