"""What every pattern has in common: the limits, and how a proposal is carried out.

A pattern decides how the model is asked. It does not touch what happens to the answer,
so none of them can be a way around the checks at dispatch.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from foreman.models.agent_state import AgentState, StopReason, ToolCall, ToolResult
from foreman.obs.tracing import ActiveSpan
from foreman.providers.base import Message, ProviderResponse
from foreman.runtime.steps import Steps, StopRun

__all__ = ["Pattern", "carry_out", "check_limits", "propose"]


class Pattern(Protocol):
    name: str

    async def turn(self, steps: Steps, state: AgentState) -> None:
        """Take the run one step further, or raise :class:`StopRun`."""
        ...


def check_limits(state: AgentState) -> None:
    if limit := state.is_over_limits():
        raise StopRun(limit, f"{len(state.steps)} steps and {state.tokens_used} tokens used")


async def propose(
    steps: Steps, state: AgentState, span: ActiveSpan, extra: Sequence[Message] = ()
) -> ProviderResponse:
    """Perceive and reason: show the model where things are, and ask what to do next."""
    window = steps.perceive(state)
    span.set(window=window.tokens, compacted=window.compacted)
    if extra:
        window = window.model_copy(update={"messages": [*window.messages, *extra]})
    response = await steps.reason(state, window)
    span.set(reasoning=response.content)
    if not response.tool_calls:
        # It says it is finished. Anything still open is handed to a person.
        raise StopRun(StopReason.COMPLETED, "The agent said it was finished.")
    return response


async def carry_out(
    steps: Steps,
    state: AgentState,
    calls: Sequence[ToolCall],
    *,
    reasoning: str = "",
    tokens: int = 0,
) -> list[ToolResult]:
    """Act and observe."""
    if state.note_actions(list(calls)):
        raise StopRun(
            StopReason.CYCLE_DETECTED,
            f"{calls[0].name} was repeated with nothing having changed",
        )
    results = await steps.act(state, calls)
    await steps.observe(state, calls, results, reasoning=reasoning, tokens=tokens)
    return results
