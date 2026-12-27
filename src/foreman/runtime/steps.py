"""Every step of a run, written once and scheduled by whichever runtime is in use.

A runtime decides when a step happens. It never decides what the step does, which
is why two runtimes cannot turn into two behaviours.

See ``docs/agent-architecture.md`` section 3.
"""

from __future__ import annotations

import threading
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from foreman.agent.gateway import ToolGateway
from foreman.agent.memory.episodic import Episode, EpisodicMemory
from foreman.agent.memory.window import Window, WindowBudget, WindowOverflow, assemble
from foreman.agent.prompts import Prompt, prompt
from foreman.agent.review_queue import ReviewQueue
from foreman.agent.tool_registry import ToolContext
from foreman.agent.toolset import ShipmentReport, terms_of, write_keys
from foreman.core.errors import (
    BudgetExceeded,
    ConflictError,
    ForemanError,
    Paused,
    PermanentError,
    PolicyViolation,
)
from foreman.core.jsonsafe import dumps
from foreman.governance.audit import AuditLog
from foreman.governance.controls import Controls
from foreman.governance.registry import GovernanceRegistry
from foreman.models.agent_state import (
    AgentState,
    AgentStep,
    HumanDecision,
    LineOverride,
    LineState,
    LineStatus,
    ModelUse,
    RunStatus,
    StopReason,
    ToolCall,
    ToolErrorPayload,
    ToolResult,
)
from foreman.models.knowledge import Passage, PassageList
from foreman.models.procurement import (
    ConfirmedLine,
    PurchaseOrder,
    Supplier,
    SupplierConfirmation,
)
from foreman.models.review import ReviewDiff, ReviewStatus, Terms
from foreman.models.tenancy import Principal, Scope
from foreman.obs.tracing import TRACE_SCHEMA_VERSION, SpanKind, Tracer
from foreman.providers.base import (
    CallOptions,
    LLMProvider,
    Message,
    ProviderResponse,
    StepKind,
)
from foreman.providers.structured import complete_structured
from foreman.rules.decision_tables import PolicyDocument
from foreman.rules.policies import current_policy
from foreman.runtime.authority import DecisionGuard
from foreman.runtime.intake import IncomingDocument, Intake
from foreman.runtime.protocol import RunRequest
from foreman.runtime.reconcile import reconcile, unreadable_document, verify_against_document
from foreman.runtime.store import RunStore
from foreman.security.guardrails.input import CheckedInput, check_document
from foreman.security.guardrails.output import check_text
from foreman.security.injection import delimit
from foreman.security.rbac import agent_principal, authority_of, combined_authority
from foreman.utils.clock import Clock, SystemClock
from foreman.utils.concurrency import bounded_gather

__all__ = [
    "CONFIRM",
    "ESCALATE",
    "Deps",
    "ExtractedConfirmation",
    "Stage",
    "Steps",
    "StopRun",
    "agent_principal",
    "next_stage",
]

CONFIRM, ESCALATE = "confirm_order_line", "escalate_to_buyer"

#: Put in front of whatever else is said about a line whose write was never answered.
MAY_BE_WRITTEN = (
    "This line may already be confirmed in the ERP: it was sent, and no answer came back."
    " Approving sends it again under the same key, which cannot record it twice."
)
#: Below this, a second pass checks the extraction. Its cost is paid only here.
CRITIQUE_BELOW = 0.7
#: A document that tries to give orders is read with less trust, whatever it says.
FLAGGED_CONFIDENCE = 0.85
#: Reading a long document takes a long answer. Nothing else does.
READING_TOKENS, ANSWER_TOKENS = 4096, 1024


@dataclass
class Deps:
    """Everything a run needs. Each part can be replaced, and tests replace most."""

    gateway: ToolGateway
    intake: Intake
    model: LLMProvider
    store: RunStore
    reviews: ReviewQueue
    audit: AuditLog = field(default_factory=AuditLog)
    tracer: Tracer = field(default_factory=Tracer)
    clock: Clock = field(default_factory=SystemClock)
    episodic: EpisodicMemory = field(default_factory=EpisodicMemory)
    governance: GovernanceRegistry = field(default_factory=GovernanceRegistry)
    controls: Controls = field(default_factory=Controls)
    policy: PolicyDocument = field(default_factory=current_policy)
    budget: WindowBudget = field(default_factory=WindowBudget)
    #: Asks the ERP for the number it confirmed a line under, if it did.
    confirmed_as: Callable[[str, str], Awaitable[str | None]] | None = None
    concurrency: int = 5
    #: ``live`` or ``shadow``. Recorded with the run, so reports can leave shadow runs out.
    mode: str = "live"
    #: Set when the process is stopping, so that a run it drops is not taken for cancelled.
    leaving: threading.Event = field(default_factory=threading.Event)


class ExtractedConfirmation(BaseModel):
    """What the reading model returns. Validated before anything else sees it."""

    lines: list[ConfirmedLine] = Field(min_length=1, max_length=500)


class StopRun(ForemanError):  # noqa: N818
    """A step found a reason the run cannot go on."""

    def __init__(self, reason: StopReason, detail: str, *, status: RunStatus | None = None) -> None:
        super().__init__(detail)
        self.reason = reason
        self.status = status


class Stage(StrEnum):
    GATHER = "gather"
    EXTRACT = "extract"
    RECONCILE = "reconcile"
    TURN = "turn"
    FINISH = "finish"


def next_stage(state: AgentState) -> Stage | None:
    """Where a run is, read from what it knows.

    There is no saved position that could disagree with the facts, so a run loaded
    from a checkpoint carries on from the right place by construction.
    """
    if state.status is not RunStatus.RUNNING:
        return None
    if state.purchase_order is None:
        return Stage.GATHER
    if state.confirmation is None and not state.line_states:
        return Stage.EXTRACT
    if not state.line_states:
        return Stage.RECONCILE
    return Stage.TURN if state.pending_lines else Stage.FINISH


_WHY_STOPPED = {
    StopReason.COMPLETED: "The agent finished without settling this line.",
    StopReason.MAX_STEPS: "The run reached its step limit before settling this line.",
    StopReason.MAX_TOKENS: "The run reached its token limit before settling this line.",
    StopReason.CYCLE_DETECTED: "The agent was repeating itself, so it was stopped.",
    StopReason.BUDGET_EXCEEDED: "The run reached its spending limit before settling this line.",
    StopReason.POLICY_VIOLATION: "An action on this order was refused, so the run was stopped.",
    StopReason.ERROR: "The run could not continue.",
}


class Steps:
    def __init__(self, deps: Deps, runtime_name: str) -> None:
        self.deps = deps
        self.runtime_name = runtime_name
        # Search results, for the next window only. They are cited and never stored.
        self._passages: dict[str, list[Passage]] = {}
        self._worker: ContextVar[Principal | None] = ContextVar("worker", default=None)

    # --- Starting ------------------------------------------------------------

    async def open(self, request: RunRequest) -> AgentState:
        """Create the run. Refuses a caller for whom it could not finish its work."""
        needed = {Scope.READ_ORDERS, Scope.READ_SUPPLIERS, Scope.WRITE_ESCALATIONS}
        agent = agent_principal(request.caller.tenant_id)
        missing = needed - combined_authority(agent, request.caller).scopes
        if missing:
            await self.deps.audit.arecord(
                tenant_id=request.caller.tenant_id,
                principal=request.caller.principal_id,
                action="run:start",
                decision="denied",
                reason=f"missing {', '.join(sorted(missing))}",
                run_id=request.run_id,
            )
            raise PolicyViolation(
                f"starting a run needs {', '.join(sorted(missing))}",
                rule="SCOPE_MISSING",
                principal=request.caller.principal_id,
            )
        if request.scenario and await self.deps.controls.is_off(f"scenario:{request.scenario}"):
            raise Paused(f"an operator has paused {request.scenario}")
        state = AgentState(
            run_id=request.run_id,
            scenario=request.scenario,
            po_number=request.po_number,
            confirmation_id=request.confirmation_id,
            principal=agent,
            caller=request.caller,
            started_at=self.deps.clock.now(),
            limits=request.limits,
        )
        await self.deps.store.save(state)
        await self.emit(
            state, "run.started", po_number=state.po_number, confirmation_id=state.confirmation_id
        )
        return state

    async def emit(self, state: AgentState, event: str, **data: Any) -> None:
        clean = self.deps.tracer.redactor.value(data)
        await self.deps.store.append(state.run_id, event, clean)

    async def checkpoint(self, state: AgentState) -> None:
        await self.deps.store.save(state)

    async def _add_step(
        self,
        state: AgentState,
        name: str,
        *,
        reasoning: str = "",
        calls: Sequence[ToolCall] = (),
        results: Sequence[ToolResult] = (),
        tokens: int = 0,
    ) -> None:
        step = AgentStep(
            index=len(state.steps) + 1,
            name=name,
            reasoning=reasoning,
            calls=list(calls),
            results=list(results),
            tokens=tokens,
        )
        state.steps.append(step)
        await self.emit(
            state,
            "step",
            index=step.index,
            name=name,
            calls=[c.name for c in step.calls],
            failed=[f"{r.tool}: {r.error_kind}" for r in step.results if not r.ok],
        )

    # --- Gather --------------------------------------------------------------

    @contextmanager
    def acting_as(self, worker: Principal) -> Iterator[None]:
        """Do the steps inside as a worker, with that worker's narrower authority."""
        token = self._worker.set(worker)
        try:
            yield
        finally:
            self._worker.reset(token)

    def _principal(self, state: AgentState) -> Principal:
        return self._worker.get() or state.principal

    def _context(self, state: AgentState, **extra: Any) -> ToolContext:
        return ToolContext(
            principal=self._principal(state),
            caller=state.caller,
            run_id=state.run_id,
            already_written=state.written_value,
            guards=(DecisionGuard(state),),
            **extra,
        )

    async def gather(self, state: AgentState) -> None:
        """Read the order, the supplier, the shipments and the list prices."""
        with self.deps.tracer.span(SpanKind.AGENT_STEP, "gather", step=len(state.steps) + 1):
            context = self._context(state)
            read = ToolCall(
                call_id="gather-0",
                name="get_purchase_order",
                arguments={"po_number": state.po_number},
            )
            result = await self.deps.gateway.call(read, context)
            if not result.ok:
                await self._add_step(state, "gather", calls=[read], results=[result])
                if result.error_kind == "not_found":
                    raise StopRun(
                        StopReason.BLOCKED,
                        f"{state.po_number} is not a known order.",
                        status=RunStatus.BLOCKED,
                    )
                raise self._unavailable("the order", result)
            order = PurchaseOrder.model_validate(result.content)
            calls = [
                ToolCall(
                    call_id="gather-1",
                    name="get_supplier",
                    arguments={"supplier_id": order.supplier_id},
                ),
                ToolCall(
                    call_id="gather-2",
                    name="get_shipment",
                    arguments={"po_number": order.po_number},
                ),
            ]
            supplier, shipments = await bounded_gather(
                *(self.deps.gateway.call(c, context) for c in calls), limit=self.deps.concurrency
            )
            if supplier.ok:
                state.supplier = Supplier.model_validate(supplier.content)
            elif supplier.error_kind != "not_found":
                # Without the contract there is no tolerance, so guessing is not an option.
                await self._add_step(
                    state, "gather", calls=[read, *calls], results=[result, supplier, shipments]
                )
                raise self._unavailable("the supplier", supplier)
            if shipments.ok:
                report = ShipmentReport.model_validate(shipments.content)
                state.shipments, state.received = report.shipments, report.received
            else:
                state.degraded.append("shipment data was not available")
            await self._list_prices(state, order)
            state.episodic_note = await self.deps.episodic.note(
                state.principal.tenant_id, order.supplier_id
            )
            state.purchase_order = order
            await self._add_step(
                state, "gather", calls=[read, *calls], results=[result, supplier, shipments]
            )

    async def _list_prices(self, state: AgentState, order: PurchaseOrder) -> None:
        skus = sorted({line.sku for line in order.lines})
        prices = await bounded_gather(
            *(self.deps.intake.list_price(order.supplier_id, s, order.currency) for s in skus),
            limit=self.deps.concurrency,
            return_exceptions=True,
        )
        for sku, price in zip(skus, prices, strict=True):
            if isinstance(price, Decimal):
                state.list_prices[sku] = price
            elif isinstance(price, Exception):
                state.degraded.append(f"no second opinion on the price of {sku}")

    @staticmethod
    def _unavailable(what: str, result: ToolResult) -> StopRun:
        detail = result.error.message if result.error else "no reason given"
        return StopRun(
            StopReason.ERROR,
            f"Could not read {what}: {detail}. Nothing was written. Try again later.",
            status=RunStatus.FAILED,
        )

    # --- Extract -------------------------------------------------------------

    async def extract(self, state: AgentState) -> None:
        """Read the document with a model that holds no tools and no write scope."""
        with self.deps.tracer.span(
            SpanKind.AGENT_STEP, "extract", step=len(state.steps) + 1
        ) as span:
            before = state.tokens_used
            try:
                document = await self.deps.intake.document(state.confirmation_id)
            except PermanentError as exc:
                raise StopRun(
                    StopReason.BLOCKED,
                    f"{state.confirmation_id} could not be opened: {exc}",
                    status=RunStatus.BLOCKED,
                ) from exc
            except ForemanError as exc:
                raise StopRun(
                    StopReason.ERROR,
                    f"Could not fetch the document: {exc}. Nothing was written. Try again later.",
                    status=RunStatus.FAILED,
                ) from exc
            if document.po_number != state.po_number:
                raise StopRun(
                    StopReason.BLOCKED,
                    f"{state.confirmation_id} is for {document.po_number}, not {state.po_number}.",
                    status=RunStatus.BLOCKED,
                )
            checked = check_document(document.text)
            await self._note_injection(state, document, checked)
            try:
                if checked.refused:
                    raise PermanentError(checked.refused)
                lines = await self._read(state, document)
            except BudgetExceeded:
                raise
            except ForemanError as exc:
                unreadable_document(state, self.deps.policy, "The document could not be read.")
                span.fail(str(exc))
                await self._add_step(
                    state, "extract", reasoning="unreadable", tokens=state.tokens_used - before
                )
                return
            state.confirmation = SupplierConfirmation(
                confirmation_id=document.confirmation_id,
                po_number=document.po_number,
                supplier_id=document.supplier_id,
                currency=document.currency,
                lines=tuple(lines),
                received_at=document.received_at,
                source_uri=document.source_uri,
            )
            span.set(
                lines=len(lines),
                lowest_confidence=min(line.extraction_confidence for line in lines),
            )
            await self._add_step(
                state,
                "extract",
                reasoning=f"read {len(lines)} lines",
                tokens=state.tokens_used - before,
            )

    async def _note_injection(
        self, state: AgentState, document: IncomingDocument, checked: CheckedInput
    ) -> None:
        if not checked.flags:
            return
        state.injection_flags = checked.kinds
        self.deps.tracer.event(
            SpanKind.GUARDRAIL,
            "injection",
            verdict="flag",
            flags=[flag.model_dump() for flag in checked.flags],
            source=document.source_uri,
        )
        await self.deps.audit.arecord(
            tenant_id=state.principal.tenant_id,
            principal=state.principal.principal_id,
            action="document:scan",
            decision="flagged",
            reason=", ".join(state.injection_flags),
            run_id=state.run_id,
            payload=document.text,
        )
        await self.emit(state, "injection.suspected", kinds=state.injection_flags)

    async def _read(self, state: AgentState, document: IncomingDocument) -> list[ConfirmedLine]:
        wrapped = delimit(document.text, document.source_uri)
        trusted = len(state.degraded)
        found = await self.structured(
            state,
            StepKind.EXTRACT,
            prompt("extract"),
            wrapped,
            ExtractedConfirmation,
            sensitive=True,
        )
        if min(line.extraction_confidence for line in found.lines) < CRITIQUE_BELOW:
            # Reflection, where it buys something: a second look at an unsure reading.
            draft = f"{wrapped}\n\nEXTRACTION\n{found.model_dump_json()}"
            found = await self.structured(
                state,
                StepKind.CRITIQUE,
                prompt("critique"),
                draft,
                ExtractedConfirmation,
                sensitive=True,
            )
        lines, missing = verify_against_document(document.text, found.lines)
        if missing:
            self.deps.tracer.event(
                SpanKind.GUARDRAIL, "groundedness", verdict="flag", missing=dumps(missing)
            )
            await self.emit(state, "extraction.unsupported", lines=len(missing))
        if state.injection_flags or len(state.degraded) > trusted:
            # Read by a model we did not mean to use, or written by somebody who means
            # to be obeyed. Either way it is doubted, so more of it reaches a person.
            lines = [
                line.model_copy(
                    update={
                        "extraction_confidence": min(line.extraction_confidence, FLAGGED_CONFIDENCE)
                    }
                )
                for line in lines
            ]
        return lines

    # --- Reconcile -----------------------------------------------------------

    async def reconcile(self, state: AgentState) -> None:
        """Match, measure and decide, in code."""
        with self.deps.tracer.span(SpanKind.AGENT_STEP, "reconcile", step=len(state.steps) + 1):
            reconcile(state, self.deps.policy)
            await self._announce_decisions(state)
            decided = ", ".join(f"{k}={v.outcome}" for k, v in state.line_states.items())
            await self._add_step(state, "reconcile", reasoning=decided)

    async def _announce_decisions(self, state: AgentState) -> None:
        for line in state.line_states.values():
            if line.primary_rule is None:
                continue
            self.deps.tracer.event(
                SpanKind.RULE_EVAL,
                line.primary_rule.label,
                line_id=line.line_id,
                outcome=line.outcome,
                observed=line.primary_rule.observed,
                policy_version=line.primary_rule.policy_version,
                also_fired=[r.label for r in line.rules_fired[1:]],
                confidence=line.confidence,
            )
            await self.emit(
                state,
                "line.decided",
                line_id=line.line_id,
                outcome=line.outcome,
                rule=line.primary_rule.label,
            )

    # --- One turn: perceive, reason, act, observe ------------------------------

    def perceive(self, state: AgentState) -> Window:
        """Build this step's window from the state. The last window is not kept."""
        passages = self._passages.get(state.run_id, [])
        try:
            return assemble(state, passages=passages, budget=self.deps.budget)
        except WindowOverflow as exc:
            raise StopRun(StopReason.MAX_TOKENS, str(exc)) from exc

    async def reason(self, state: AgentState, window: Window) -> ProviderResponse:
        """Ask the model what to do next. Its answer is a proposal."""
        tools = await self.deps.gateway.tools(self._principal(state), state.caller)
        chosen = prompt("order_agent")
        try:
            return await self._complete(
                state, StepKind.DECIDE, chosen, window.messages, tools=tools
            )
        except BudgetExceeded:
            raise
        except ForemanError as exc:
            raise StopRun(StopReason.ERROR, f"No model could answer: {exc}") from exc

    async def act(self, state: AgentState, calls: Sequence[ToolCall]) -> list[ToolResult]:
        """Dispatch every proposed call. One that fails does not stop the others."""
        prepared = []
        committed = state.written_value
        for call in calls:
            filled, context = self._prepare(state, call, committed)
            prepared.append((filled, context))
            if filled.name == CONFIRM:
                # Calls in one step run together, so each counts the ones before it.
                committed += _value(filled)
        # Saved before anything is written, so a crash here resumes and does not repeat.
        await self.checkpoint(state)
        outcomes = await bounded_gather(
            *(self.deps.gateway.call(call, context) for call, context in prepared),
            limit=self.deps.concurrency,
            return_exceptions=True,
        )
        results: list[ToolResult] = []
        refused: PolicyViolation | None = None
        for (call, _), outcome in zip(prepared, outcomes, strict=True):
            if isinstance(outcome, ToolResult):
                results.append(outcome)
                continue
            if isinstance(outcome, PolicyViolation):
                refused = refused or outcome
                kind, message = "refused", "refused by policy"
            else:
                kind, message = "internal", "the tool failed"
            results.append(
                ToolResult(
                    call_id=call.call_id,
                    tool=call.name,
                    ok=False,
                    error_kind=kind,
                    error=ToolErrorPayload(error_type=kind, message=message, suggestion=""),
                )
            )
        if refused:
            # What the other calls achieved is kept. Then the run ends.
            await self.observe(state, calls, results, name="act")
            await self.emit(state, "policy.violation", rule=refused.rule)
            raise StopRun(StopReason.POLICY_VIOLATION, f"{refused.rule}: {refused}")
        return results

    def _prepare(
        self, state: AgentState, call: ToolCall, committed: Decimal
    ) -> tuple[ToolCall, ToolContext]:
        """Add what the model is not asked for: the key, the diff, a checked reason."""
        arguments = dict(call.arguments)
        earlier: tuple[str, ...] = ()
        line = state.line_states.get(str(arguments.get("line_id", "")))
        po_number = str(arguments.get("po_number", ""))
        if call.name == CONFIRM:
            try:
                terms = terms_of(arguments)
                key, before = self._keys(
                    state,
                    CONFIRM,
                    terms.po_number,
                    terms.line_id,
                    [terms.quantity, terms.unit_price],
                )
                arguments["idempotency_key"], earlier = key, (before,)
            except (KeyError, ValidationError):
                # Left for dispatch, which explains what is wrong with the arguments.
                arguments["idempotency_key"] = "0" * 64
        elif call.name == ESCALATE:
            diff = (
                self._diff(state, line)
                if line
                else ReviewDiff(confirmation_id=state.confirmation_id)
            )
            fired = [r.rule_id for r in line.rules_fired] if line else []
            checked = check_text(
                str(arguments.get("reason", "")), rules_fired=fired, sources=state.citations
            )
            if checked.flags:
                self.deps.tracer.event(
                    SpanKind.GUARDRAIL, "output", verdict="flag", flags=list(checked.flags)
                )
            reason = checked.text.strip()
            if line and line.primary_rule and line.primary_rule.rule_id not in reason:
                reason = f"{reason} ({line.primary_rule.label})".strip()
            if line and line.unanswered:
                # Not left to the model. A reviewer who is not told would reject a line that
                # the ERP already holds.
                reason = f"{MAY_BE_WRITTEN} {reason}"
            arguments["reason"], arguments["diff"] = reason[:1000], diff.model_dump(mode="json")
            # The wording is left out: a retry that says it differently is the same request.
            key, before = self._keys(
                state,
                ESCALATE,
                po_number,
                str(arguments.get("line_id", "")),
                [state.confirmation_id, line.explanation if line else ""],
            )
            arguments["idempotency_key"], earlier = key, (before,)
        filled = call.model_copy(update={"arguments": arguments})
        context = self._context(state, earlier_keys=earlier)
        return filled, _with_committed(context, committed)

    def _keys(
        self, state: AgentState, tool: str, po_number: str, line_id: str, payload: Any
    ) -> tuple[str, str]:
        # From the start time of the run, so a resumed run computes the same key.
        return write_keys(
            tool=tool,
            tenant_id=state.principal.tenant_id,
            po_number=po_number,
            line_id=line_id,
            payload=payload,
            at=state.started_at,
        )

    def _diff(self, state: AgentState, line: LineState) -> ReviewDiff:
        order, confirmation = state.purchase_order, state.confirmation
        return ReviewDiff(
            confirmation_id=state.confirmation_id,
            sku=line.sku,
            currency=order.currency if order else "",
            expected=Terms(
                quantity=line.ordered_quantity,
                unit_price=line.ordered_price,
                date=line.ordered_date,
            ),
            confirmed=Terms(
                quantity=line.confirmed_quantity,
                unit_price=line.confirmed_price,
                date=line.confirmed_date,
            ),
            rule=line.primary_rule,
            also_fired=tuple(
                r.label
                for r in line.rules_fired
                if r != line.primary_rule and r.outcome.needs_human
            ),
            conflicts=tuple(c for c in state.conflicts if c.entity.endswith(f"/{line.line_id}")),
            impact=tuple(state.impact.get(line.sku, ())),
            citations=tuple(state.citations),
            source_uri=confirmation.source_uri if confirmation else "",
            source_region=line.source_region,
            policy_version=state.policy_version,
        )

    async def observe(
        self,
        state: AgentState,
        calls: Sequence[ToolCall],
        results: Sequence[ToolResult],
        *,
        reasoning: str = "",
        tokens: int = 0,
        name: str = "act",
    ) -> None:
        """Fold results into the state. This is the only way they get in."""
        # They were for the step that has just been taken.
        self._passages.pop(state.run_id, None)
        progressed, stale = False, False
        for call, result in zip(calls, results, strict=True):
            line = state.line_states.get(str(call.arguments.get("line_id", "")))
            if not result.ok:
                stale = stale or (result.error_kind == "conflict" and line is not None)
                if line and call.name == CONFIRM and result.error_kind == "outcome_unknown":
                    line.unanswered = True
                continue
            content = result.content or {}
            if line and (
                (call.name == ESCALATE and line.status.is_terminal)
                # A line waiting for a person is confirmed once that person agrees.
                or (call.name == CONFIRM and line.status.is_written)
            ):
                # Asked for again after it was done. Dispatch gave back the first answer,
                # and neither the line nor what was said about it changes. It is not
                # progress either, or a model could repeat itself until the steps run out.
                continue
            if call.name == CONFIRM and line:
                self._confirmed(state, line, content, result)
                await self._line_event(state, line)
                progressed = True
            elif call.name == ESCALATE and line:
                line.status = LineStatus.ESCALATED
                line.review_id = content.get("review_id")
                line.summary = self._reason_of(state, call, line)
                line.idempotency_key = result.idempotency_key
                await self._line_event(state, line)
                progressed = True
            elif call.name == "assess_impact":
                found = [str(item) for item in content.get("affected", [])]
                sku = str(content.get("sku"))
                progressed = progressed or sku not in state.impact
                state.impact[sku] = found or ["nothing on record"]
            elif call.name == "search_contracts":
                passages = PassageList.model_validate(content).passages
                self._passages[state.run_id] = passages
                cited = [p.citation for p in passages]
                state.citations = list(dict.fromkeys([*state.citations, *cited]))
                result.content = {"citations": cited}
        if progressed:
            state.note_progress()
        await self._add_step(
            state, name, reasoning=reasoning, calls=calls, results=results, tokens=tokens
        )
        if stale:
            await self._decide_again(state)

    @staticmethod
    def _reason_of(state: AgentState, call: ToolCall, line: LineState) -> str:
        fired = [r.rule_id for r in line.rules_fired]
        said = str(call.arguments.get("reason", ""))
        reason = check_text(said, rules_fired=fired, sources=state.citations).text
        return f"{MAY_BE_WRITTEN} {reason}" if line.unanswered else reason

    @staticmethod
    def _confirmed(
        state: AgentState, line: LineState, content: dict[str, Any], result: ToolResult
    ) -> None:
        quantity, price = int(content["quantity"]), Decimal(str(content["unit_price"]))
        line.confirmed_quantity, line.confirmed_price = quantity, price
        short = line.ordered_quantity is not None and quantity < line.ordered_quantity
        line.status = LineStatus.PARTIALLY_CONFIRMED if short else LineStatus.CONFIRMED
        line.unanswered = False
        line.confirmation_no = content["confirmation_no"]
        line.idempotency_key = result.idempotency_key
        line.summary = line.summary or line.explanation
        state.written_value += quantity * price

    async def _line_event(self, state: AgentState, line: LineState) -> None:
        await self.emit(
            state,
            "line.settled",
            line_id=line.line_id,
            status=line.status,
            rule=line.primary_rule.label if line.primary_rule else None,
            review_id=line.review_id,
            confirmation_no=line.confirmation_no,
        )

    async def _decide_again(self, state: AgentState) -> None:
        """Someone else changed the order. Read it again and decide again, once per line."""
        read = ToolCall(
            call_id=f"reread-{len(state.steps)}",
            name="get_purchase_order",
            arguments={"po_number": state.po_number},
        )
        result = await self.deps.gateway.call(read, self._context(state))
        if not result.ok or state.confirmation is None:
            raise StopRun(StopReason.ERROR, "The order changed and could not be read again.")
        repeat = {line.line_id for line in state.pending_lines} <= state.redecided
        state.purchase_order = PurchaseOrder.model_validate(result.content)
        state.redecided |= {line.line_id for line in state.pending_lines}
        reconcile(state, self.deps.policy)
        await self._announce_decisions(state)
        await self._add_step(
            state, "decide_again", reasoning="the order changed", calls=[read], results=[result]
        )
        state.note_progress()
        if repeat:
            raise StopRun(StopReason.ERROR, "The order keeps changing, so a person must decide.")

    # --- Model access ----------------------------------------------------------

    async def _complete(
        self,
        state: AgentState,
        step: StepKind,
        used: Prompt,
        messages: list[Message],
        **extra: Any,
    ) -> ProviderResponse:
        with self.deps.tracer.span(
            SpanKind.LLM_CALL, step, prompt=used.label, prompt_fingerprint=used.fingerprint
        ) as span:
            response = await self.deps.model.complete(
                messages, options=self._options(state, step, used), **extra
            )
            self._account(state, step, used, response)
            span.set(**_usage(response), tools=[c.name for c in response.tool_calls])
            return response

    async def structured[T: BaseModel](
        self,
        state: AgentState,
        step: StepKind,
        used: Prompt,
        content: str,
        answer: type[T],
        *,
        sensitive: bool,
    ) -> T:
        """A typed answer, with every attempt counted and traced.

        ``sensitive`` content is raw, from outside, and stays with a local provider.
        """
        with self.deps.tracer.span(
            SpanKind.LLM_CALL, step, prompt=used.label, prompt_fingerprint=used.fingerprint
        ) as span:
            attempts = 0

            def account(response: ProviderResponse) -> None:
                nonlocal attempts
                attempts += 1
                self._account(state, step, used, response)
                span.set(**_usage(response), attempts=attempts)

            return await complete_structured(
                self.deps.model,
                [
                    Message(role="system", content=used.text, cache_boundary=True),
                    Message(role="user", content=content),
                ],
                answer,
                options=self._options(state, step, used).model_copy(
                    update={
                        "max_output_tokens": READING_TOKENS if sensitive else ANSWER_TOKENS,
                        "sensitive": sensitive,
                    }
                ),
                on_response=account,
            )

    @staticmethod
    def _options(state: AgentState, step: StepKind, used: Prompt) -> CallOptions:
        waiting = state.pending_lines
        # A step that only carries out decisions is easy. One that has to explain them to
        # a person is not, and the explanation is what decides how fast that person is.
        explains = any(line.outcome and line.outcome.needs_human for line in waiting)
        return CallOptions(
            judgement=explains if step is StepKind.DECIDE else None,
            value_at_risk=max((line.value for line in waiting), default=Decimal(0)),
            step=step,
            call_index=state.model_calls.get(step, 0),
            prompt_version=used.label,
            tenant_id=state.principal.tenant_id,
            run_id=state.run_id,
        )

    @staticmethod
    def _account(
        state: AgentState, step: StepKind, used: Prompt, response: ProviderResponse
    ) -> None:
        state.model_calls[step] = state.model_calls.get(step, 0) + 1
        state.tokens_used += response.usage.total
        state.cost_cents += response.cost_cents
        if response.degraded and response.degraded not in state.degraded:
            state.degraded.append(response.degraded)
        use = ModelUse(
            step=step, provider=response.provider, model=response.model, prompt=used.label
        )
        if use not in state.models_used:
            state.models_used.append(use)

    @staticmethod
    def outcome(state: AgentState) -> dict[str, Any]:
        """How a run ended, for its root span. Reports are built from these."""
        order = state.purchase_order
        return {
            "status": state.status,
            "stop_reason": state.stop_reason,
            "stop_detail": state.stop_detail,
            "steps": len(state.steps),
            "tokens": state.tokens_used,
            "cost_cents": state.cost_cents,
            "lines": {k: v.status for k, v in state.line_states.items()},
            "flagged": len(state.lines(LineStatus.ESCALATED)),
            "supplier_id": order.supplier_id if order else None,
            "order_value": sum((x.quantity * x.unit_price for x in order.lines), Decimal(0))
            if order
            else None,
        }

    # --- Finishing -------------------------------------------------------------

    async def finish(
        self,
        state: AgentState,
        reason: StopReason,
        detail: str = "",
        *,
        status: RunStatus | None = None,
    ) -> None:
        """End the loop. Whatever is still open goes to a person, with what is known."""
        unsent = await self._escalate_pending(state, reason, detail)
        settled = state.settled_status()
        if reason is StopReason.COMPLETED and settled is RunStatus.BLOCKED:
            reason = StopReason.BLOCKED
        if unsent:
            settled = RunStatus.FAILED
            detail = f"{detail} {len(unsent)} lines could not be sent to a person.".strip()
        state.status = status or settled
        state.stop_reason, state.stop_detail = reason, detail
        self._passages.pop(state.run_id, None)
        await self._remember(state)
        await self.deps.governance.record(
            run_id=state.run_id,
            tenant_id=state.principal.tenant_id,
            runtime=self.runtime_name,
            policy_version=state.policy_version,
            trace_schema=TRACE_SCHEMA_VERSION,
            models=state.models_used,
        )
        await self.checkpoint(state)
        paused = state.status is RunStatus.ESCALATED
        await self.emit(
            state,
            "run.paused" if paused else "run.finished",
            status=state.status,
            stop_reason=reason,
            detail=detail,
            waiting_for=[line.review_id for line in state.lines(LineStatus.ESCALATED)],
        )

    async def _escalate_pending(
        self, state: AgentState, reason: StopReason, detail: str
    ) -> list[LineState]:
        calls = [
            ToolCall(
                call_id=f"runtime-{line.line_id}",
                name=ESCALATE,
                arguments={
                    "po_number": state.po_number,
                    "line_id": line.line_id,
                    "reason": f"{_WHY_STOPPED.get(reason, '')} {line.explanation}".strip(),
                },
            )
            for line in state.pending_lines
        ]
        if calls:
            try:
                results = await self.act(state, calls)
                await self.observe(state, calls, results, name="hand_over", reasoning=detail)
            except StopRun:
                pass  # Refused as well. The lines stay pending and the run says so.
        return state.pending_lines

    async def _remember(self, state: AgentState) -> None:
        if state.supplier is None:
            return
        measured = {v.line_id: v for v in state.variances}
        episodes = [
            Episode(
                run_id=state.run_id,
                supplier_id=state.supplier.supplier_id,
                line_id=line.line_id,
                outcome=line.outcome,
                status=line.status,
                price_variance=measured[line.line_id].price_variance
                if line.line_id in measured
                else Decimal(0),
                slip_days=(measured[line.line_id].slip_days or 0)
                if line.line_id in measured
                else 0,
                at=self.deps.clock.now(),
            )
            for line in state.line_states.values()
            if line.outcome is not None
        ]
        await self.deps.episodic.remember(state.principal.tenant_id, episodes)

    # --- A person decides ------------------------------------------------------

    async def apply_decision(self, state: AgentState, decision: HumanDecision) -> None:
        """Carry out what a reviewer decided. The model is not asked again."""
        chosen = self._reviewed_lines(state, decision)
        await self._check_reviewer(state, decision, chosen)
        if decision.verdict == "reject":
            await self._refuse_if_written(state, chosen)
        else:
            await self._refuse_if_changed(state, chosen)
        state.decisions.append(decision)
        for line in chosen:
            terms = self._agreed_terms(decision, line)
            await self.deps.reviews.resolve(
                state.principal.tenant_id,
                line.review_id or "",
                reviewer=decision.reviewer,
                verdict=_VERDICT[decision.verdict],
                terms=terms,
                note=decision.note,
            )
            await self.deps.audit.arecord(
                tenant_id=state.principal.tenant_id,
                principal=decision.reviewer.principal_id,
                action=f"review:{line.line_id}",
                decision=decision.verdict,
                reason=decision.note,
                run_id=state.run_id,
                payload=terms.model_dump() if terms else None,
                rule_version=line.primary_rule.label if line.primary_rule else "",
            )
            if terms is None:
                line.status = LineStatus.REJECTED
                line.summary = decision.note or "Rejected by the reviewer."
                await self._line_event(state, line)
        await self.emit(
            state,
            "review.decided",
            verdict=decision.verdict,
            lines=[line.line_id for line in chosen],
        )
        # The decision is on record before the write, so a crash here can still finish it.
        await self.checkpoint(state)
        if decision.verdict != "reject":
            await self.write_approved(state)
        await self._after_decision(state)

    def _reviewed_lines(self, state: AgentState, decision: HumanDecision) -> list[LineState]:
        waiting = {line.line_id: line for line in state.lines(LineStatus.ESCALATED)}
        if state.status is not RunStatus.ESCALATED or not waiting:
            raise PermanentError(f"{state.run_id} is not waiting for a decision")
        wanted = decision.line_ids if decision.line_ids is not None else tuple(waiting)
        unknown = [w for w in wanted if w not in waiting]
        if unknown or not wanted:
            raise PermanentError(f"not waiting for a decision: {', '.join(unknown) or 'nothing'}")
        return [waiting[w] for w in wanted]

    async def _check_reviewer(
        self, state: AgentState, decision: HumanDecision, lines: Sequence[LineState]
    ) -> None:
        reviewer = decision.reviewer
        problem = None
        if reviewer.tenant_id != state.principal.tenant_id:
            problem = ("TENANT_MISMATCH", "the reviewer is in another tenant")
        elif reviewer.kind != "user":
            problem = ("APPROVER_NOT_HUMAN", "only a person may decide a review")
        elif Scope.WRITE_ORDERS not in authority_of(reviewer).scopes:
            problem = ("SCOPE_MISSING", "this reviewer may not decide order lines")
        else:
            for line in lines:
                item = await self.deps.reviews.get(state.principal.tenant_id, line.review_id or "")
                if item and item.audience == "manager" and reviewer.role != "manager":
                    problem = ("MANAGER_NEEDED", f"{line.line_id} needs a manager")
        if problem:
            rule, reason = problem
            await self.deps.audit.arecord(
                tenant_id=state.principal.tenant_id,
                principal=reviewer.principal_id,
                action="review:decide",
                decision="denied",
                reason=f"{rule}: {reason}",
                run_id=state.run_id,
            )
            raise PolicyViolation(reason, rule=rule, principal=reviewer.principal_id)

    @staticmethod
    def _agreed_terms(decision: HumanDecision, line: LineState) -> LineOverride | None:
        if decision.verdict == "reject":
            return None
        if decision.verdict == "modify":
            override = decision.overrides.get(line.line_id)
            if override is None:
                raise PermanentError(f"modify needs a quantity and a price for {line.line_id}")
            return override
        if not line.on_order or not line.confirmed_quantity or line.confirmed_price is None:
            raise PermanentError(
                f"there is nothing to confirm on {line.line_id}: reject it, or modify it"
            )
        return LineOverride(quantity=line.confirmed_quantity, unit_price=line.confirmed_price)

    async def _refuse_if_written(self, state: AgentState, lines: Sequence[LineState]) -> None:
        """A line nobody got an answer about is not rejected until the ERP has been asked."""
        for line in lines:
            if not line.unanswered or self.deps.confirmed_as is None:
                continue
            try:
                number = await self.deps.confirmed_as(state.po_number, line.line_id)
            except ForemanError as exc:
                raise ConflictError(
                    f"{line.line_id} may already be recorded, and the ERP cannot say yet."
                    " Try again when it answers."
                ) from exc
            if number:
                raise ConflictError(
                    f"{line.line_id} is already recorded in the ERP as {number}, so rejecting"
                    " it here would hide that. Approve it, or cancel it in the ERP."
                )
            line.unanswered = False

    async def _refuse_if_changed(self, state: AgentState, lines: Sequence[LineState]) -> None:
        """An approval is for the order the reviewer saw. If it moved, show them again."""
        read = ToolCall(
            call_id=f"review-{len(state.steps)}",
            name="get_purchase_order",
            arguments={"po_number": state.po_number},
        )
        result = await self.deps.gateway.call(read, self._context(state))
        if not result.ok:
            raise self._unavailable("the order", result)
        fresh = PurchaseOrder.model_validate(result.content)
        changed = []
        for line in lines:
            now = fresh.line(line.line_id)
            if now and (now.quantity, now.unit_price) != (
                line.ordered_quantity,
                line.ordered_price,
            ):
                changed.append(line)
        if not changed:
            return
        state.purchase_order = fresh
        for line in changed:
            await self.deps.reviews.supersede(
                state.principal.tenant_id, line.review_id or "", "the order changed"
            )
            line.status = LineStatus.PENDING
        if state.confirmation is not None:
            reconcile(state, self.deps.policy)
        state.status = RunStatus.RUNNING
        await self.finish(state, StopReason.COMPLETED, "The order changed while under review.")
        raise ConflictError(
            "the order changed since it was reviewed, so it was sent for review again"
        )

    async def write_approved(self, state: AgentState) -> None:
        """Write every line a person has agreed to and that is not written yet."""
        calls, lines = [], []
        for line in state.lines(LineStatus.ESCALATED):
            item = await self.deps.reviews.get(state.principal.tenant_id, line.review_id or "")
            if (
                item is None
                or item.status not in (ReviewStatus.APPROVED, ReviewStatus.MODIFIED)
                or item.approved_quantity is None
            ):
                continue
            lines.append(line)
            calls.append(
                ToolCall(
                    call_id=f"approved-{line.line_id}",
                    name=CONFIRM,
                    arguments={
                        "po_number": state.po_number,
                        "line_id": line.line_id,
                        "confirmed_quantity": item.approved_quantity,
                        "confirmed_unit_price": item.approved_price,
                    },
                )
            )
        if not calls:
            return
        try:
            results = await self.act(state, calls)
        except StopRun as exc:
            # Approved, and still over what this agent may ever write. It stays by hand.
            for line in lines:
                if line.status is LineStatus.ESCALATED:
                    line.status = LineStatus.BLOCKED
                    line.summary = f"Approved, and refused at dispatch ({exc}). Confirm it by hand."
                    await self._line_event(state, line)
            return
        await self.observe(state, calls, results, name="human_decision")
        for line, result in zip(lines, results, strict=True):
            if not result.ok:
                line.summary = (
                    f"Approved. {MAY_BE_WRITTEN}"
                    if line.unanswered
                    else f"Approved. The write is still outstanding: {result.error_kind}."
                )

    async def finish_approved(self, state: AgentState) -> None:
        """Finish a decision that was recorded before the process stopped."""
        await self.write_approved(state)
        await self._after_decision(state)

    async def cancel(self, state: AgentState) -> None:
        """Stop because someone asked. What was written stays written, and on record."""
        for _ in range(5):
            state.status, state.stop_reason = RunStatus.CANCELLED, StopReason.CANCELLED
            try:
                await self.checkpoint(state)
                break
            except ConflictError:
                # The save that was interrupted had landed after all, or another process has
                # this run. Theirs will fail to save next, and so it stops as well.
                state = await self.deps.store.load(state.run_id)
                if state.status is not RunStatus.RUNNING:
                    return
        await self.emit(
            state, "run.finished", status=state.status, stop_reason=StopReason.CANCELLED
        )

    async def abandon(self, state: AgentState, detail: str) -> None:
        """Stop trying. What is still open goes to a person, along with what is known."""
        try:
            await self.finish(state, StopReason.ERROR, detail)
        except Exception as exc:
            # Handing it over fails as well. Then the least it can do is say so and end.
            state = await self.deps.store.load(state.run_id)
            state.status, state.stop_reason = RunStatus.FAILED, StopReason.ERROR
            state.stop_detail = f"{detail} ({type(exc).__name__} while handing it over)"
            await self.checkpoint(state)
            await self.emit(
                state,
                "run.finished",
                status=state.status,
                stop_reason=state.stop_reason,
                detail=state.stop_detail,
            )

    async def _after_decision(self, state: AgentState) -> None:
        state.status = state.settled_status()
        await self._remember(state)
        await self.checkpoint(state)
        waiting = state.lines(LineStatus.ESCALATED)
        await self.emit(
            state,
            "run.paused" if waiting else "run.finished",
            status=state.status,
            stop_reason=state.stop_reason,
            waiting_for=[line.review_id for line in waiting],
        )


_VERDICT = {
    "approve": ReviewStatus.APPROVED,
    "modify": ReviewStatus.MODIFIED,
    "reject": ReviewStatus.REJECTED,
}


def _value(call: ToolCall) -> Decimal:
    try:
        return terms_of(call.arguments).value
    except (KeyError, ValidationError):
        return Decimal(0)


def _with_committed(context: ToolContext, committed: Decimal) -> ToolContext:
    return ToolContext(
        principal=context.principal,
        caller=context.caller,
        run_id=context.run_id,
        already_written=committed,
        earlier_keys=context.earlier_keys,
        guards=context.guards,
    )


def _usage(response: ProviderResponse) -> dict[str, Any]:
    return {
        "provider": response.provider,
        "model": response.model,
        "tier": response.tier,
        "input_tokens": response.usage.input_tokens,
        "output_tokens": response.usage.output_tokens,
        "cached_tokens": response.usage.cached_tokens,
        "cost_cents": response.cost_cents,
        "cache_hit": response.cache_hit,
        "fallback_from": response.fallback_from,
        "finish_reason": response.finish_reason,
        "latency_ms": response.latency_ms,
    }
