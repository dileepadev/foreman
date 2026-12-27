"""The supervisor and its workers, as a graph with nothing hidden in it.

The supervisor reads where the run is and hands the next piece to one worker. A worker
answers to the supervisor and never to another worker. Each has only the authority its
piece needs: whoever reads documents from outside holds no tools at all, and whoever
prepares cases for people cannot touch an order.

What is handed over is typed, and it names things without describing them. The facts are
in the run store, once. So the position kept here cannot disagree with them, and holds
nothing about anybody.

See ``docs/agent-architecture.md`` section 7.4.
"""

from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime as GraphCall
from langgraph.types import interrupt
from pydantic import BaseModel, ConfigDict

from foreman.core.errors import BudgetExceeded, ForemanError
from foreman.models.agent_state import AgentState, HumanDecision, RunStatus, StopReason
from foreman.models.tenancy import Principal
from foreman.obs.tracing import SpanKind
from foreman.runtime.patterns.base import Pattern
from foreman.runtime.steps import Stage, Steps, StopRun, next_stage

__all__ = ["PERSON", "Position", "Resumption", "Worker", "WorkerRequest", "WorkerResult", "build"]

SUPERVISOR, PERSON = "supervisor", "person"


class Worker(StrEnum):
    #: Checks figures against the systems of record. Reads, never writes.
    VERIFICATION = "verification"
    #: Reads the supplier's document. No tools, no scopes.
    EXTRACTION = "extraction"
    #: Carries out decisions with tools, as the agent.
    DECISION = "decision"
    #: Hands what is open to people, and closes the run.
    ESCALATION = "escalation"


_ROLE = {
    Worker.VERIFICATION: "verifier",
    Worker.EXTRACTION: "extractor",
    Worker.ESCALATION: "escalator",
}
_WORKER_FOR = {
    Stage.GATHER: Worker.VERIFICATION,
    Stage.EXTRACT: Worker.EXTRACTION,
    Stage.RECONCILE: Worker.VERIFICATION,
    Stage.TURN: Worker.DECISION,
    Stage.FINISH: Worker.ESCALATION,
}


class WorkerRequest(BaseModel):
    """What the supervisor asks for."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str
    worker: Worker
    stage: Stage
    #: Lines still open when it was asked.
    lines: tuple[str, ...] = ()
    #: Why the run is being closed, when a worker could not go on.
    reason: StopReason | None = None
    status: RunStatus | None = None


class WorkerResult(BaseModel):
    """What came of it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str
    worker: Worker
    stage: Stage
    outcome: Literal["done", "stopped", "nothing_to_do"]
    settled: tuple[str, ...] = ()
    reason: StopReason | None = None
    status: RunStatus | None = None


class Position(TypedDict, total=False):
    """Where a run is. This is all that LangGraph saves."""

    run_id: str
    request: dict[str, Any] | None
    result: dict[str, Any] | None
    next: str


@dataclass
class Resumption:
    """Goes along with one call and is never saved: who decided, and what went wrong."""

    decision: HumanDecision | None = None
    error: ForemanError | None = None


def assign(state: AgentState, result: WorkerResult | None) -> WorkerRequest | None:
    """The next piece of work, or nothing when the run has ended or needs a person."""
    stage = next_stage(state)
    if stage is None:
        return None
    lines = tuple(line.line_id for line in state.pending_lines)
    if result and result.outcome == "stopped":
        return WorkerRequest(
            run_id=state.run_id,
            worker=Worker.ESCALATION,
            stage=Stage.FINISH,
            lines=lines,
            reason=result.reason,
            status=result.status,
        )
    return WorkerRequest(run_id=state.run_id, worker=_WORKER_FOR[stage], stage=stage, lines=lines)


class Nodes:
    def __init__(self, steps: Steps, pattern: Pattern) -> None:
        self._steps = steps
        self._pattern = pattern

    async def supervisor(self, state: Position) -> Position:
        run = await self._steps.deps.store.load(state["run_id"])
        before = state.get("result")
        request = assign(run, WorkerResult.model_validate(before) if before else None)
        if request:
            asked = request.model_dump(mode="json")
            return {"request": asked, "result": None, "next": request.worker.value}
        waiting = run.status is RunStatus.ESCALATED
        return {"request": None, "result": None, "next": PERSON if waiting else END}

    def worker(self, name: Worker) -> Any:
        async def work(state: Position) -> Position:
            request = WorkerRequest.model_validate(state["request"])
            if request.worker is not name:
                raise ValueError(f"{name} was handed work for {request.worker}")
            result = await self._hand_over(request)
            return {"request": None, "result": result.model_dump(mode="json")}

        return work

    async def _hand_over(self, request: WorkerRequest) -> WorkerResult:
        steps = self._steps
        with steps.deps.tracer.span(
            SpanKind.HANDOFF, request.worker, request=request.model_dump(mode="json")
        ) as span:
            state = await steps.deps.store.load(request.run_id)
            result = await self._work(state, request)
            span.set(result=result.model_dump(mode="json"))
            return result

    async def _work(self, state: AgentState, request: WorkerRequest) -> WorkerResult:
        about: dict[str, Any] = {
            "run_id": request.run_id,
            "worker": request.worker,
            "stage": request.stage,
        }
        closing = request.stage is Stage.FINISH
        if next_stage(state) is not request.stage and not (closing and request.reason):
            # It was done, and the process stopped before that could be noted here.
            return WorkerResult(**about, outcome="nothing_to_do")
        reason: StopReason | None = None
        status: RunStatus | None = None
        with steps_as(self._steps, state, request.worker):
            try:
                await self._stage(state, request)
            except StopRun as stop:
                reason, status, state.stop_detail = stop.reason, stop.status, str(stop)
            except BudgetExceeded as exc:
                reason, state.stop_detail = StopReason.BUDGET_EXCEEDED, str(exc)
        if state.status is RunStatus.RUNNING:
            await self._steps.checkpoint(state)
        still_open = {line.line_id for line in state.pending_lines}
        return WorkerResult(
            **about,
            outcome="stopped" if reason else "done",
            settled=tuple(x for x in request.lines if x not in still_open),
            reason=reason,
            status=status,
        )

    async def _stage(self, state: AgentState, request: WorkerRequest) -> None:
        match request.stage:
            case Stage.GATHER:
                await self._steps.gather(state)
            case Stage.EXTRACT:
                await self._steps.extract(state)
            case Stage.RECONCILE:
                await self._steps.reconcile(state)
            case Stage.TURN:
                await self._pattern.turn(self._steps, state)
            case Stage.FINISH:
                await self._steps.finish(
                    state,
                    request.reason or StopReason.COMPLETED,
                    state.stop_detail,
                    status=request.status,
                )

    async def person(self, state: Position, *, runtime: GraphCall[Resumption]) -> Position:
        """Stop here until somebody decides, for days if it takes days."""
        interrupt({"run_id": state["run_id"]})
        call = runtime.context
        if call and call.decision:
            run = await self._steps.deps.store.load(state["run_id"])
            try:
                await self._steps.apply_decision(run, call.decision)
            except ForemanError as exc:
                # Not raised here. The graph would keep this answer and give it again to
                # the next person who asks, after it was refused.
                call.error = exc
        return {"next": SUPERVISOR}


def steps_as(steps: Steps, run: AgentState, worker: Worker) -> AbstractContextManager[None]:
    role = _ROLE.get(worker)
    if role is None:
        return steps.acting_as(run.principal)
    return steps.acting_as(
        Principal(
            principal_id=f"agent:{worker}",
            tenant_id=run.principal.tenant_id,
            role=role,
            kind="agent",
        )
    )


def build(steps: Steps, pattern: Pattern) -> StateGraph[Position, Resumption, Position, Position]:
    """The whole of the control flow. Compile it with somewhere to keep positions."""
    nodes = Nodes(steps, pattern)
    graph = StateGraph(Position, context_schema=Resumption)
    graph.add_node(SUPERVISOR, nodes.supervisor)
    graph.add_node(PERSON, nodes.person)
    graph.add_edge(START, SUPERVISOR)
    graph.add_edge(PERSON, SUPERVISOR)
    for worker in Worker:
        graph.add_node(worker.value, nodes.worker(worker))
        graph.add_edge(worker.value, SUPERVISOR)
    graph.add_conditional_edges(
        SUPERVISOR, lambda state: state["next"], [*(w.value for w in Worker), PERSON, END]
    )
    return graph
