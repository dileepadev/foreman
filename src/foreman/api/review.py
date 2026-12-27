"""The review queue: a comparison to decide on, and the decision."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict, Field, model_validator

from foreman.agent.review_queue import AlreadyDecided, QueueStats
from foreman.api.context import Caller, ServiceDep, need
from foreman.api.history import RunView, view
from foreman.core.errors import NotFound
from foreman.core.types import Money
from foreman.models.agent_state import HumanDecision, LineOverride
from foreman.models.review import ReviewItem, ReviewStatus
from foreman.models.tenancy import Scope

__all__ = ["router"]

router = APIRouter(prefix="/reviews", tags=["reviews"])


class Change(BaseModel):
    field: str
    expected: str
    confirmed: str


class ReviewView(BaseModel):
    """What someone needs to decide in seconds: what differs, which rule, and where to look."""

    review_id: str
    run_id: str
    po_number: str
    line_id: str
    status: ReviewStatus
    #: ``buyer``, or ``manager`` once it is overdue or too large.
    audience: str
    summary: str
    created_at: datetime
    due_at: datetime
    sku: str
    currency: str
    changes: list[Change]
    #: What confirming it would commit, and what was ordered.
    confirmed_value: Money
    ordered_value: Money
    rule: dict[str, Any] | None
    also_fired: tuple[str, ...]
    conflicts: list[dict[str, Any]]
    impact: tuple[str, ...]
    citations: tuple[str, ...]
    source_uri: str
    source_region: str
    decided_by: str
    note: str

    @classmethod
    def of(cls, item: ReviewItem) -> ReviewView:
        diff = item.diff
        return cls(
            review_id=item.review_id,
            run_id=item.run_id,
            po_number=item.po_number,
            line_id=item.line_id,
            status=item.status,
            audience=item.audience,
            summary=item.summary,
            created_at=item.created_at,
            due_at=item.due_at,
            sku=diff.sku,
            currency=diff.currency,
            changes=[Change(field=n, expected=e, confirmed=c) for n, e, c in diff.changes()],
            confirmed_value=diff.confirmed.value,
            ordered_value=diff.expected.value,
            rule=diff.rule.model_dump(mode="json") if diff.rule else None,
            also_fired=diff.also_fired,
            conflicts=[c.model_dump(mode="json") for c in diff.conflicts],
            impact=diff.impact,
            citations=diff.citations,
            source_uri=diff.source_uri,
            source_region=diff.source_region,
            decided_by=item.decided_by,
            note=item.note,
        )


class Decide(BaseModel):
    model_config = ConfigDict(extra="forbid")

    verdict: Literal["approve", "reject", "modify"]
    #: For ``modify``: the terms to write instead.
    quantity: int | None = Field(default=None, gt=0)
    unit_price: Money | None = Field(default=None, gt=0)
    note: str = Field(default="", max_length=1000)
    #: The reviewer's own view that this did not need them. It is how escalation is tuned.
    needless: bool = False

    @model_validator(mode="after")
    def _terms_go_with_modify(self) -> Decide:
        given = self.quantity is not None and self.unit_price is not None
        if self.verdict == "modify" and not given:
            raise ValueError("modify needs a quantity and a unit_price")
        if self.verdict != "modify" and (self.quantity or self.unit_price):
            raise ValueError(f"{self.verdict} takes no quantity and no unit_price")
        return self


@router.get("")
async def reviews(
    svc: ServiceDep,
    caller: Caller,
    status: ReviewStatus | None = ReviewStatus.OPEN,
    run_id: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[ReviewView]:
    """Lines waiting for a person, oldest first."""
    need(caller, Scope.READ_ORDERS)
    found = await svc.foreman.deps.reviews.items(caller.tenant_id, status=status, run_id=run_id)
    return [ReviewView.of(i) for i in found[:limit]]


@router.get("/stats")
async def stats(svc: ServiceDep, caller: Caller) -> QueueStats:
    """How long the queue is, and how old. The number to watch."""
    need(caller, Scope.READ_ORDERS)
    return await svc.foreman.deps.reviews.stats(caller.tenant_id)


async def _item(svc: ServiceDep, caller: Caller, review_id: str) -> ReviewItem:
    found = await svc.foreman.deps.reviews.get(caller.tenant_id, review_id)
    if found is None:
        raise NotFound(f"no review {review_id}")
    return found


@router.get("/{review_id}")
async def review(review_id: str, svc: ServiceDep, caller: Caller) -> ReviewView:
    need(caller, Scope.READ_ORDERS)
    return ReviewView.of(await _item(svc, caller, review_id))


@router.post("/{review_id}/decision")
async def decide(review_id: str, body: Decide, svc: ServiceDep, caller: Caller) -> RunView:
    """Approve, reject or change one line. The run carries it out and answers with the result."""
    item = await _item(svc, caller, review_id)
    if item.status is not ReviewStatus.OPEN:
        raise AlreadyDecided(f"{review_id} is already {item.status}")
    overrides = {}
    if body.verdict == "modify" and body.quantity is not None and body.unit_price is not None:
        overrides[item.line_id] = LineOverride(quantity=body.quantity, unit_price=body.unit_price)
    decision = HumanDecision(
        verdict=body.verdict,
        reviewer=caller,
        note=body.note,
        line_ids=(item.line_id,),
        overrides=overrides,
    )
    await svc.foreman.decide(item.run_id, decision, needless=body.needless, runtime=svc.runtime)
    return view(await svc.foreman.deps.store.load(item.run_id, tenant_id=caller.tenant_id))
