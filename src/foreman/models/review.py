"""What a reviewer sees: a comparison, not a transcript.

Someone who has to read a trace to approve a line will stop reading carefully by
the fifth one.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from foreman.core.types import Money
from foreman.models.decisions import RuleRef, SourceConflict

__all__ = ["ReviewDiff", "ReviewItem", "ReviewStatus", "Terms"]


class Terms(BaseModel):
    """One side of the comparison."""

    model_config = ConfigDict(frozen=True)

    quantity: int | None = None
    unit_price: Money | None = None
    date: str | None = None

    @property
    def value(self) -> Decimal:
        if self.quantity is None or self.unit_price is None:
            return Decimal(0)
        return self.quantity * self.unit_price


class ReviewDiff(BaseModel):
    """Expected against confirmed, the rule that fired, and where to look."""

    model_config = ConfigDict(frozen=True)

    confirmation_id: str
    sku: str = ""
    currency: str = ""
    expected: Terms = Field(default_factory=Terms)
    confirmed: Terms = Field(default_factory=Terms)
    rule: RuleRef | None = None
    also_fired: tuple[str, ...] = ()
    conflicts: tuple[SourceConflict, ...] = ()
    impact: tuple[str, ...] = ()
    citations: tuple[str, ...] = ()
    source_uri: str = ""
    source_region: str = ""
    policy_version: int | None = None

    def changes(self) -> list[tuple[str, str, str]]:
        """``(field, expected, confirmed)`` for each field that differs."""
        rows: list[tuple[str, Any, Any]] = [
            ("quantity", self.expected.quantity, self.confirmed.quantity),
            ("unit_price", self.expected.unit_price, self.confirmed.unit_price),
            ("date", self.expected.date, self.confirmed.date),
        ]
        return [(n, str(e or "—"), str(c or "—")) for n, e, c in rows if e != c]


class ReviewStatus(StrEnum):
    OPEN = "open"
    APPROVED = "approved"
    REJECTED = "rejected"
    MODIFIED = "modified"
    EXPIRED = "expired"


class ReviewItem(BaseModel):
    review_id: str
    tenant_id: str
    run_id: str
    po_number: str
    line_id: str
    #: Who may decide it: ``buyer`` or ``manager``.
    audience: str
    summary: str
    diff: ReviewDiff
    created_at: datetime
    due_at: datetime
    status: ReviewStatus = ReviewStatus.OPEN
    escalations: int = 0
    decided_by: str = ""
    decided_role: str = ""
    decided_at: datetime | None = None
    note: str = ""
    #: The exact terms a person agreed to, when they agreed.
    approved_quantity: int | None = None
    approved_price: Money | None = None
