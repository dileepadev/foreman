"""What a guardrail receives and what it answers.

No action guardrail consults a model. Each is a function of the principal, the
tool and the payload, so it still holds when the model has been fooled.
"""

from __future__ import annotations

from decimal import Decimal
from enum import StrEnum
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from foreman.core.types import Money
from foreman.models.tenancy import Principal, Scope

__all__ = [
    "ActionGuardrail",
    "ActionRequest",
    "Approval",
    "ApprovalSource",
    "LineTerms",
    "Verdict",
    "VerdictKind",
]


class VerdictKind(StrEnum):
    ALLOW = "allow"
    FLAG = "flag"
    HUMAN = "human_required"
    BLOCK = "block"


class Verdict(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: VerdictKind
    guardrail: str
    rule: str = ""
    reason: str = ""

    @property
    def allows(self) -> bool:
        return self.kind in (VerdictKind.ALLOW, VerdictKind.FLAG)


class LineTerms(BaseModel):
    """Exactly what a write would commit us to, read from its arguments."""

    model_config = ConfigDict(frozen=True)

    po_number: str
    line_id: str
    quantity: int
    unit_price: Money

    @property
    def value(self) -> Decimal:
        return self.quantity * self.unit_price


class Approval(BaseModel):
    """A person's decision on one line, at exact terms.

    Bound to the terms on purpose. Approving 80 units at 12.50 does not approve
    800 units at 12.50, whoever asks.
    """

    model_config = ConfigDict(frozen=True)

    review_id: str
    reviewer: Principal
    po_number: str
    line_id: str
    quantity: int
    unit_price: Money


class ActionRequest(BaseModel):
    """A proposed action, after the model chose it and before anything happened."""

    model_config = ConfigDict(frozen=True)

    tool: str
    mutates: bool
    required_scope: Scope
    arguments: dict[str, Any]
    #: The money this call would commit, computed from its arguments.
    value: Money = Field(default=0, ge=0, validate_default=True)
    tool_max_value: Money | None = None
    idempotency_key: str | None = None
    principal: Principal
    #: Who the agent acts for. The agent may never do more than this caller may.
    caller: Principal
    run_id: str = ""
    #: Money this run has already committed.
    already_written: Money = Field(default=0, validate_default=True)
    terms: LineTerms | None = None
    approval: Approval | None = None


class ApprovalSource(Protocol):
    """Where approvals are looked up.

    An approval is never an argument. A caller that could pass one in could also
    make one up, so dispatch looks for a decision a person recorded, at these terms.
    """

    async def approval_for(self, tenant_id: str, terms: LineTerms) -> Approval | None: ...


class ActionGuardrail(Protocol):
    @property
    def name(self) -> str: ...

    async def check(self, request: ActionRequest) -> Verdict: ...
