"""The same steps, scheduled by LangGraph.

What it adds is a position that outlives the process: a run waiting for a person is a
graph stopped at ``interrupt()``, and a decision is what it is resumed with.

Needs the ``graph`` dependency group. See ADR-002 in ``docs/decisions.md``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.types import Command
from langsmith import tracing_context

from foreman.models.agent_state import AgentState, HumanDecision, RunStatus
from foreman.runtime.base import RunControl, handle
from foreman.runtime.graph import PERSON, Position, Resumption, build
from foreman.runtime.patterns.base import Pattern
from foreman.runtime.protocol import RunHandle
from foreman.runtime.steps import Deps

__all__ = ["LangGraphRuntime", "Positions"]


class Positions:
    """Where LangGraph keeps its place: a file, or memory when there is no file."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._memory = InMemorySaver()

    @asynccontextmanager
    async def open(self) -> AsyncIterator[BaseCheckpointSaver[Any]]:
        """For one stretch of one run, so that nothing is left open between them."""
        if self._path is None:
            yield self._memory
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        async with AsyncSqliteSaver.from_conn_string(str(self._path)) as saver:
            yield saver


class LangGraphRuntime(RunControl):
    name = "langgraph"

    def __init__(
        self, deps: Deps, positions: Positions | None = None, pattern: Pattern | None = None
    ) -> None:
        super().__init__(deps, pattern)
        self._positions = positions or Positions()
        self._graph = build(self.steps, self.pattern)

    def drawing(self) -> str:
        """The graph as Mermaid, from the graph itself."""
        return self._graph.compile().get_graph().draw_mermaid()

    async def _drive(self, state: AgentState) -> RunHandle:
        about = {
            "mode": self.deps.mode,
            "pattern": self.pattern.name,
            "po_number": state.po_number,
            "caller": state.caller.principal_id,
        }
        with self.tracing(state, state.scenario or "run", **about) as stretch:
            try:
                # Saved first: the workers read the run from the store.
                await self.steps.checkpoint(state)
                await self._go(state, Resumption())
            except asyncio.CancelledError:
                await self.interrupted(await self.deps.store.load(state.run_id))
                raise
            stretch.state = await self.deps.store.load(state.run_id)
        return handle(stretch.state)

    async def resume(self, run_id: str, decision: HumanDecision) -> RunHandle:
        state = await self.deps.store.load(run_id, tenant_id=decision.reviewer.tenant_id)
        call = Resumption(decision=decision)
        with self.tracing(state, "resume") as stretch:
            await self._go(state, call)
            if call.error:
                raise call.error
            stretch.state = await self.deps.store.load(run_id)
        return handle(stretch.state)

    async def _go(self, state: AgentState, call: Resumption) -> None:
        """Run the graph until the run ends or somebody is needed."""
        config: Any = {
            "configurable": {"thread_id": state.run_id},
            # Two steps for every turn, and some to begin and end with. The run's own limit
            # is reached long before this one.
            "recursion_limit": 2 * state.limits.max_steps + 30,
        }
        # Its own tracing service is switched on by an environment variable. Ours is the only
        # record that leaves here, because ours has had the personal data taken out.
        with tracing_context(enabled=False):
            async with self._positions.open() as saver:
                graph = self._graph.compile(checkpointer=saver)

                async def go(given: Position | Command[Any]) -> bool:
                    """True when it stopped for a person."""
                    await graph.ainvoke(given, config, context=call, durability="sync")
                    return (await graph.aget_state(config)).next == (PERSON,)

                if call.decision:
                    waiting = (await graph.aget_state(config)).next == (PERSON,)
                    # No position here: another runtime started it, or the file is gone. The
                    # facts are in the store, so the graph can find its own way back.
                    if waiting or await go({"run_id": state.run_id}):
                        await go(Command(resume=True))
                    else:
                        await self.steps.apply_decision(state, call.decision)
                else:
                    await go({"run_id": state.run_id, "request": None, "result": None})
                after = await self.deps.store.load(state.run_id)
                if after.status not in (RunStatus.RUNNING, RunStatus.ESCALATED):
                    # Nothing will ask for this place again.
                    await saver.adelete_thread(state.run_id)
