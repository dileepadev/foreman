"""The agent loop, by hand.

Perceive, reason, act, observe, until one of four things stops it: the work is
done, too many steps, too many tokens, or going round in circles. A spending limit
is a fifth, enforced before each model call rather than here.

Every stop leaves a reason and everything established so far. "I gave up" is not
an escalation. "Four of five lines are done, and line 3 could not be read" is.
"""

from __future__ import annotations

import asyncio

from foreman.core.errors import BudgetExceeded
from foreman.models.agent_state import AgentState, RunStatus, StopReason
from foreman.runtime.base import RunControl, handle
from foreman.runtime.protocol import RunHandle
from foreman.runtime.steps import Stage, StopRun, next_stage

__all__ = ["NativeRuntime"]


class NativeRuntime(RunControl):
    """A ``while`` loop and a run store. Needs nothing but Pydantic."""

    name = "native"

    async def _drive(self, state: AgentState) -> RunHandle:
        about = {
            "mode": self.deps.mode,
            "pattern": self.pattern.name,
            "po_number": state.po_number,
            "caller": state.caller.principal_id,
        }
        with self.tracing(state, state.scenario or "run", **about):
            try:
                while stage := next_stage(state):
                    await self._advance(state, stage)
                    if state.status is RunStatus.RUNNING:
                        await self.steps.checkpoint(state)
            except StopRun as stop:
                await self.steps.finish(state, stop.reason, str(stop), status=stop.status)
            except BudgetExceeded as exc:
                await self.steps.finish(state, StopReason.BUDGET_EXCEEDED, str(exc))
            except asyncio.CancelledError:
                await self.interrupted(state)
                raise
        return handle(state)

    async def _advance(self, state: AgentState, stage: Stage) -> None:
        match stage:
            case Stage.GATHER:
                await self.steps.gather(state)
            case Stage.EXTRACT:
                await self.steps.extract(state)
            case Stage.RECONCILE:
                await self.steps.reconcile(state)
            case Stage.TURN:
                await self.pattern.turn(self.steps, state)
            case Stage.FINISH:
                await self.steps.finish(state, StopReason.COMPLETED)
