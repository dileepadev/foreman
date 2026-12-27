"""Plan everything first, then do it, with independent steps side by side.

One call to the model however many lines there are, and a plan a person could read
before anything runs. What it gives up: a step cannot use what an earlier one found.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from foreman.agent.prompts import prompt
from foreman.core.errors import BudgetExceeded, ForemanError
from foreman.core.jsonsafe import dumps
from foreman.models.agent_state import AgentState, StopReason, ToolCall
from foreman.obs.tracing import SpanKind
from foreman.providers.base import StepKind
from foreman.runtime.patterns.base import carry_out, check_limits
from foreman.runtime.steps import Steps, StopRun

__all__ = ["Plan", "PlanExecute", "PlannedCall"]

MAX_PLANS = 3


class PlannedCall(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int
    tool: str
    arguments: dict[str, Any]
    #: Calls that must have finished first.
    after: tuple[int, ...] = ()


class Plan(BaseModel):
    calls: list[PlannedCall] = Field(max_length=500)


@dataclass
class _Progress:
    plan: Plan
    done: set[int] = field(default_factory=set)

    def ready(self) -> list[PlannedCall]:
        return [c for c in self.plan.calls if c.id not in self.done and set(c.after) <= self.done]


class PlanExecute:
    name = "plan_execute"

    def __init__(self) -> None:
        # Not saved. A run that is picked up again makes a new plan from what is left.
        self._plans: dict[str, _Progress] = {}

    async def turn(self, steps: Steps, state: AgentState) -> None:
        check_limits(state)
        with steps.deps.tracer.span(SpanKind.AGENT_STEP, "turn", step=len(state.steps) + 1) as span:
            before, made = state.tokens_used, state.run_id not in self._plans
            if made:
                self._plans[state.run_id] = await self._plan(steps, state)
            progress = self._plans[state.run_id]
            batch = progress.ready()
            span.set(planned=len(progress.plan.calls), batch=len(batch), replanned=made)
            if not batch:
                # The plan is used up and lines are still open.
                del self._plans[state.run_id]
                return
            ok = False
            try:
                results = await carry_out(
                    steps,
                    state,
                    [
                        ToolCall(call_id=f"plan-{c.id}", name=c.tool, arguments=c.arguments)
                        for c in batch
                    ],
                    reasoning=f"plan: {len(progress.plan.calls)} calls" if made else "",
                    tokens=state.tokens_used - before,
                )
                ok = all(r.ok for r in results)
            finally:
                if not ok or not state.pending_lines:
                    self._plans.pop(state.run_id, None)
            progress.done |= {c.id for c in batch}

    async def _plan(self, steps: Steps, state: AgentState) -> _Progress:
        if state.model_calls.get(StepKind.PLAN, 0) >= MAX_PLANS:
            raise StopRun(StopReason.COMPLETED, f"{MAX_PLANS} plans did not settle every line.")
        window = steps.perceive(state)
        tools = await steps.deps.gateway.tools(state.principal, state.caller)
        offered = "\n".join(
            f"- {t.name}: {t.description} Arguments: {dumps(t.input_schema)}" for t in tools
        )
        content = f"{window.messages[-1].content}\n\nTOOLS\n{offered}"
        try:
            plan = await steps.structured(
                state, StepKind.PLAN, prompt("plan"), content, Plan, sensitive=False
            )
        except BudgetExceeded:
            raise
        except ForemanError as exc:
            raise StopRun(StopReason.ERROR, f"No plan could be made: {exc}") from exc
        return _Progress(plan)
