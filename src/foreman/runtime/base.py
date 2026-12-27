"""What every runtime does the same way, because it is not about scheduling."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from foreman.models.agent_state import AgentState, HumanDecision, RunStatus
from foreman.runtime.patterns.base import Pattern
from foreman.runtime.patterns.react import ReAct
from foreman.runtime.protocol import RunEvent, RunHandle, RunRequest
from foreman.runtime.steps import Deps, Steps

__all__ = ["RunControl", "Stretch", "handle"]


def handle(state: AgentState) -> RunHandle:
    return RunHandle(
        run_id=state.run_id,
        status=state.status,
        stop_reason=state.stop_reason,
        detail=state.stop_detail,
    )


@dataclass
class Stretch:
    """The state a stretch of a run ended with. A runtime that reloads it says so here."""

    state: AgentState


class RunControl:
    """Opening, watching and ending runs. A runtime adds how one is driven."""

    name = "none"

    def __init__(self, deps: Deps, pattern: Pattern | None = None) -> None:
        self.deps = deps
        self.steps = Steps(deps, self.name)
        self.pattern = pattern or ReAct()

    async def _drive(self, state: AgentState) -> RunHandle:
        raise NotImplementedError

    # --- Starting and carrying on --------------------------------------------

    async def open(self, request: RunRequest) -> RunHandle:
        return handle(await self.steps.open(request))

    async def start(self, request: RunRequest) -> RunHandle:
        return await self._drive(await self.steps.open(request))

    async def recover(self, run_id: str) -> RunHandle:
        state = await self.deps.store.load(run_id)
        if state.status is RunStatus.ESCALATED:
            # Decided, and stopped before the write. Only the write is left.
            with self.tracing(state, "recover"):
                await self.steps.finish_approved(state)
            return handle(state)
        # Whether the last action landed is unknown, so trying it again is not a loop.
        # Its idempotency key is what makes that safe.
        state.note_progress()
        return await self._drive(state)

    async def resume(self, run_id: str, decision: HumanDecision) -> RunHandle:
        state = await self.deps.store.load(run_id, tenant_id=decision.reviewer.tenant_id)
        with self.tracing(state, "resume"):
            await self.steps.apply_decision(state, decision)
        return handle(state)

    # --- Ending ----------------------------------------------------------------

    async def cancel(self, run_id: str) -> RunHandle:
        state = await self.deps.store.load(run_id)
        if state.status is RunStatus.RUNNING:
            await self.steps.cancel(state)
        return handle(await self.deps.store.load(run_id))

    async def abandon(self, run_id: str, detail: str) -> RunHandle:
        state = await self.deps.store.load(run_id)
        if state.status is RunStatus.RUNNING:
            with self.tracing(state, "abandon"):
                await self.steps.abandon(state, detail)
        return handle(await self.deps.store.load(run_id))

    async def interrupted(self, state: AgentState) -> None:
        """The task was cancelled. Decide whether that ends the run.

        When the whole process is stopping, nobody decided to end this run. It stays as
        it was last saved, and whoever starts next carries it on.
        """
        if not self.deps.leaving.is_set():
            await asyncio.shield(self.steps.cancel(state))

    # --- Watching --------------------------------------------------------------

    def stream(self, run_id: str) -> AsyncIterator[RunEvent]:
        return self.deps.store.follow(run_id)

    async def state(self, run_id: str) -> AgentState:
        return await self.deps.store.load(run_id)

    @contextmanager
    def tracing(self, state: AgentState, name: str, **about: Any) -> Iterator[Stretch]:
        """A root span for one stretch of a run. How it ended is on it."""
        with self.deps.tracer.run(
            state.run_id, state.principal.tenant_id, name, runtime=self.name, **about
        ) as span:
            stretch = Stretch(state)
            yield stretch
            span.set(**self.steps.outcome(stretch.state))
