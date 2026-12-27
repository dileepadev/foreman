"""Everything a run has established, held as typed data outside the context window.

The model never edits this. Tool results are parsed into it, so a malformed value
fails where it enters. It holds no live handles, so a run can be written to disk,
wait days for a person, and continue in another process.

See ``docs/memory.md`` section 3.
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from foreman.core.jsonsafe import canonical_dumps
from foreman.core.types import Money
from foreman.models.decisions import FollowUp, Outcome, RuleRef, SourceConflict, Variance
from foreman.models.procurement import PurchaseOrder, Shipment, Supplier, SupplierConfirmation
from foreman.models.tenancy import Principal

__all__ = [
    "AgentState",
    "AgentStep",
    "HumanDecision",
    "LineOverride",
    "LineState",
    "LineStatus",
    "ModelUse",
    "RunLimits",
    "RunStatus",
    "StopReason",
    "ToolCall",
    "ToolErrorPayload",
    "ToolResult",
    "action_signature",
]


class ToolCall(BaseModel):
    """A proposed action. Proposed is the important word."""

    call_id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ToolErrorPayload(BaseModel):
    error_type: str
    message: str
    suggestion: str


class ToolResult(BaseModel):
    call_id: str
    tool: str
    ok: bool
    content: dict[str, Any] | None = None
    #: ``validation``, ``not_found``, ``conflict``, ``precondition`` can be corrected by
    #: the model. ``unavailable`` and ``human_required`` cannot.
    error_kind: str | None = None
    error: ToolErrorPayload | None = None
    latency_ms: int = Field(default=0, ge=0)
    #: True when an idempotency key matched and an earlier result was returned.
    replayed: bool = False
    idempotency_key: str | None = None


class AgentStep(BaseModel):
    index: int
    name: str
    reasoning: str = ""
    calls: list[ToolCall] = Field(default_factory=list)
    results: list[ToolResult] = Field(default_factory=list)
    tokens: int = 0


class StopReason(StrEnum):
    COMPLETED = "COMPLETED"
    MAX_STEPS = "MAX_STEPS"
    MAX_TOKENS = "MAX_TOKENS"
    CYCLE_DETECTED = "CYCLE_DETECTED"
    BUDGET_EXCEEDED = "BUDGET_EXCEEDED"
    POLICY_VIOLATION = "POLICY_VIOLATION"
    BLOCKED = "BLOCKED"
    CANCELLED = "CANCELLED"
    ERROR = "ERROR"


class RunStatus(StrEnum):
    """Where the work stands. ``StopReason`` says why the loop ended; this says what next."""

    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    ESCALATED = "ESCALATED"
    BLOCKED = "BLOCKED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class LineStatus(StrEnum):
    PENDING = "PENDING"
    CONFIRMED = "CONFIRMED"
    PARTIALLY_CONFIRMED = "PARTIALLY_CONFIRMED"
    ESCALATED = "ESCALATED"
    REJECTED = "REJECTED"
    BLOCKED = "BLOCKED"

    @property
    def is_terminal(self) -> bool:
        return self is not LineStatus.PENDING

    @property
    def is_written(self) -> bool:
        return self in (LineStatus.CONFIRMED, LineStatus.PARTIALLY_CONFIRMED)


class LineState(BaseModel):
    """One line's facts, decision and outcome. Lines succeed and fail on their own."""

    line_id: str
    sku: str = ""
    status: LineStatus = LineStatus.PENDING
    on_order: bool = True
    ordered_quantity: int | None = None
    ordered_price: Money | None = None
    ordered_date: str | None = None
    confirmed_quantity: int | None = None
    confirmed_price: Money | None = None
    confirmed_date: str | None = None
    remainder_date: str | None = None
    confidence: float = 1.0
    source_region: str = ""
    outcome: Outcome | None = None
    primary_rule: RuleRef | None = None
    rules_fired: list[RuleRef] = Field(default_factory=list)
    explanation: str = ""
    follow_ups: list[FollowUp] = Field(default_factory=list)
    summary: str = ""
    review_id: str | None = None
    idempotency_key: str | None = None
    confirmation_no: str | None = None
    #: A write was sent and never answered. The system of record may hold it.
    unanswered: bool = False
    evidence: list[str] = Field(default_factory=list)

    @property
    def value(self) -> Decimal:
        if self.confirmed_quantity is None or self.confirmed_price is None:
            return Decimal(0)
        return self.confirmed_quantity * self.confirmed_price


class LineOverride(BaseModel):
    model_config = ConfigDict(frozen=True)

    quantity: int = Field(gt=0)
    unit_price: Money = Field(gt=0)


class HumanDecision(BaseModel):
    """What a reviewer decided. ``modify`` confirms at the reviewer's own terms."""

    model_config = ConfigDict(frozen=True)

    reviewer: Principal
    verdict: Literal["approve", "reject", "modify"]
    #: Lines it covers. ``None`` means every escalated line.
    line_ids: tuple[str, ...] | None = None
    overrides: dict[str, LineOverride] = Field(default_factory=dict)
    note: str = Field(default="", max_length=2000)


class ModelUse(BaseModel):
    """A model that served a run, and the prompt it was given. Says where the data went."""

    model_config = ConfigDict(frozen=True)

    step: str
    provider: str
    model: str
    prompt: str = ""


class RunLimits(BaseModel):
    model_config = ConfigDict(frozen=True)

    max_steps: int = Field(default=12, gt=0)
    max_tokens: int = Field(default=40_000, gt=0)
    #: How many recent actions cycle detection looks at.
    cycle_window: int = Field(default=8, ge=2)


def action_signature(call: ToolCall) -> str:
    """Tool name plus canonical arguments. Argument order and spacing do not matter."""
    arguments = {
        k: " ".join(v.split()) if isinstance(v, str) else v for k, v in call.arguments.items()
    }
    return hashlib.sha256(canonical_dumps([call.name, arguments]).encode()).hexdigest()[:16]


class AgentState(BaseModel):
    run_id: str
    scenario: str | None = None
    po_number: str
    confirmation_id: str
    #: The agent's own identity, and the caller it acts for.
    principal: Principal
    caller: Principal
    started_at: datetime
    limits: RunLimits = Field(default_factory=RunLimits)

    purchase_order: PurchaseOrder | None = None
    supplier: Supplier | None = None
    confirmation: SupplierConfirmation | None = None
    shipments: list[Shipment] = Field(default_factory=list)
    #: Booked in by the warehouse, by line.
    received: dict[str, int] = Field(default_factory=dict)
    #: The portal's list price, by part: the second opinion on ``unit_price``.
    list_prices: dict[str, Money] = Field(default_factory=dict)
    line_states: dict[str, LineState] = Field(default_factory=dict)
    variances: list[Variance] = Field(default_factory=list)
    conflicts: list[SourceConflict] = Field(default_factory=list)
    citations: list[str] = Field(default_factory=list)
    #: What a late part affects, by part number.
    impact: dict[str, list[str]] = Field(default_factory=dict)
    injection_flags: list[str] = Field(default_factory=list)
    episodic_note: str = ""
    policy_version: int | None = None

    steps: list[AgentStep] = Field(default_factory=list)
    model_calls: dict[str, int] = Field(default_factory=dict)
    models_used: list[ModelUse] = Field(default_factory=list)
    tokens_used: int = Field(default=0, ge=0)
    cost_cents: Money = Field(default=Decimal(0), ge=0)
    written_value: Money = Field(default=Decimal(0), ge=0)
    #: Signatures since the last change of state. A write or a decision clears it.
    recent_actions: list[str] = Field(default_factory=list)
    #: What was missing when the run went ahead without it, such as shipment data.
    degraded: list[str] = Field(default_factory=list)
    #: Lines already decided a second time after someone else changed them.
    redecided: set[str] = Field(default_factory=set)
    #: Bumped on every save. A stale copy cannot overwrite a newer one.
    revision: int = 0

    status: RunStatus = RunStatus.RUNNING
    stop_reason: StopReason | None = None
    stop_detail: str = ""
    decisions: list[HumanDecision] = Field(default_factory=list)

    # --- Stopping conditions -------------------------------------------------

    def is_over_limits(self) -> StopReason | None:
        """The step or token ceiling that has been reached, if any."""
        if len(self.steps) >= self.limits.max_steps:
            return StopReason.MAX_STEPS
        if self.tokens_used >= self.limits.max_tokens:
            return StopReason.MAX_TOKENS
        return None

    def note_actions(self, calls: list[ToolCall]) -> bool:
        """Record actions. True when one repeats with nothing having changed since.

        Comparing only the last two calls misses ``A B A B``. Looking for any repeat
        inside a window catches consecutive repeats, oscillation and longer cycles.
        """
        repeated = False
        for call in calls:
            signature = action_signature(call)
            repeated = repeated or signature in self.recent_actions
            self.recent_actions.append(signature)
        del self.recent_actions[: -self.limits.cycle_window]
        return repeated

    def note_progress(self) -> None:
        """State changed, so asking the same question again is no longer a loop."""
        self.recent_actions.clear()

    # --- Views ---------------------------------------------------------------

    def lines(self, *statuses: LineStatus) -> list[LineState]:
        return [line for line in self.line_states.values() if line.status in statuses]

    @property
    def pending_lines(self) -> list[LineState]:
        return self.lines(LineStatus.PENDING)

    @property
    def all_lines_terminal(self) -> bool:
        return bool(self.line_states) and not self.pending_lines

    def settled_status(self) -> RunStatus:
        """What the run amounts to, read from its lines."""
        statuses = {line.status for line in self.line_states.values()}
        if LineStatus.ESCALATED in statuses:
            return RunStatus.ESCALATED
        if LineStatus.BLOCKED in statuses:
            return RunStatus.BLOCKED
        return RunStatus.COMPLETED if statuses else RunStatus.FAILED
