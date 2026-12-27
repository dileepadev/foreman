"""Decisions waiting for a person, and the record of what they decided.

An unreviewed item is never left alone. It moves up to a manager when it is late,
and expires, visibly, when nobody acts. A queue nobody watches ends up being
approved without being read.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timedelta
from typing import Any

from pydantic import BaseModel

from foreman.core.errors import PermanentError, PolicyViolation
from foreman.core.jsonsafe import loads
from foreman.models.agent_state import LineOverride
from foreman.models.review import ReviewDiff, ReviewItem, ReviewStatus
from foreman.models.tenancy import Principal
from foreman.security.guardrails.base import Approval, LineTerms
from foreman.utils.clock import Clock, SystemClock
from foreman.utils.sqlite import Database

__all__ = ["AlreadyDecided", "QueueStats", "ReviewQueue"]


class AlreadyDecided(PermanentError):  # noqa: N818
    """Someone got there first. The first decision stands."""


class QueueStats(BaseModel):
    open: int
    overdue: int
    oldest_hours: float
    by_status: dict[str, int]


class ReviewQueue:
    name = "review_queue"

    def __init__(
        self,
        db: Database | None = None,
        *,
        clock: Clock | None = None,
        sla: timedelta = timedelta(hours=24),
    ) -> None:
        self._db = db or Database()
        self._clock = clock or SystemClock()
        self._sla = sla
        self._listeners: list[Callable[[str, ReviewItem], Awaitable[None]]] = []
        self._db.script(
            """
            CREATE TABLE IF NOT EXISTS reviews (
                review_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, run_id TEXT NOT NULL,
                subject TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL,
                body TEXT NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS one_open_review
                ON reviews (tenant_id, subject) WHERE status = 'open';
            CREATE INDEX IF NOT EXISTS reviews_by_run ON reviews (tenant_id, run_id);
            """
        )

    def subscribe(self, listener: Callable[[str, ReviewItem], Awaitable[None]]) -> None:
        """Be told ``(event, item)`` when an item is ``opened``, ``overdue`` or ``expired``."""
        self._listeners.append(listener)

    async def _tell(self, event: str, item: ReviewItem) -> None:
        for listener in self._listeners:
            await listener(event, item)

    @staticmethod
    def _load(body: str) -> ReviewItem:
        return ReviewItem.model_validate(loads(body))

    @staticmethod
    def _save(db: sqlite3.Connection, item: ReviewItem) -> None:
        db.execute(
            "UPDATE reviews SET status = ?, body = ? WHERE review_id = ?",
            (item.status, item.model_dump_json(), item.review_id),
        )

    async def open(
        self,
        *,
        tenant_id: str,
        run_id: str,
        po_number: str,
        line_id: str,
        audience: str,
        summary: str,
        diff: ReviewDiff,
    ) -> tuple[ReviewItem, bool]:
        """Add an item, or return the one already open for this line of this document."""
        now = self._clock.now()
        item = ReviewItem(
            review_id=f"rev_{uuid.uuid4().hex[:12]}",
            tenant_id=tenant_id,
            run_id=run_id,
            po_number=po_number,
            line_id=line_id,
            audience=audience,
            summary=summary,
            diff=diff,
            created_at=now,
            due_at=now + self._sla,
        )
        subject = f"{diff.confirmation_id}\x1f{po_number}\x1f{line_id}"

        def work(db: sqlite3.Connection) -> tuple[ReviewItem, bool]:
            row = db.execute(
                "SELECT body FROM reviews WHERE tenant_id = ? AND subject = ? AND status = 'open'",
                (tenant_id, subject),
            ).fetchone()
            if row:
                return self._load(row[0]), False
            db.execute(
                "INSERT INTO reviews VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    item.review_id,
                    tenant_id,
                    run_id,
                    subject,
                    item.status,
                    now.isoformat(),
                    item.model_dump_json(),
                ),
            )
            return item, True

        found, created = await self._db.awrite(work)
        if created:
            await self._tell("opened", found)
        return found, created

    async def get(self, tenant_id: str, review_id: str) -> ReviewItem | None:
        rows = await self._db.aquery(
            "SELECT body FROM reviews WHERE tenant_id = ? AND review_id = ?", (tenant_id, review_id)
        )
        return self._load(rows[0][0]) if rows else None

    async def items(
        self, tenant_id: str, *, status: ReviewStatus | None = None, run_id: str | None = None
    ) -> list[ReviewItem]:
        sql, args = "SELECT body FROM reviews WHERE tenant_id = ?", [tenant_id]
        if status:
            sql, args = sql + " AND status = ?", [*args, status.value]
        if run_id:
            sql, args = sql + " AND run_id = ?", [*args, run_id]
        rows = await self._db.aquery(sql + " ORDER BY created_at, review_id", args)
        return [self._load(row[0]) for row in rows]

    async def resolve(
        self,
        tenant_id: str,
        review_id: str,
        *,
        reviewer: Principal,
        verdict: ReviewStatus,
        terms: LineOverride | None = None,
        note: str = "",
    ) -> ReviewItem:
        """Close an item. ``terms`` are what was agreed, when something was."""
        if reviewer.kind != "user":
            raise PolicyViolation(
                "only a person may decide a review",
                rule="APPROVER_NOT_HUMAN",
                principal=reviewer.principal_id,
            )
        now = self._clock.now()

        def work(db: sqlite3.Connection) -> ReviewItem:
            row = db.execute(
                "SELECT body FROM reviews WHERE tenant_id = ? AND review_id = ?",
                (tenant_id, review_id),
            ).fetchone()
            if row is None:
                raise PermanentError(f"no review {review_id}")
            item = self._load(row[0])
            if item.status is not ReviewStatus.OPEN:
                raise AlreadyDecided(f"{review_id} is already {item.status}")
            decided = item.model_copy(
                update={
                    "status": verdict,
                    "decided_by": reviewer.principal_id,
                    "decided_role": reviewer.role,
                    "decided_at": now,
                    "note": note,
                    "approved_quantity": terms.quantity if terms else None,
                    "approved_price": terms.unit_price if terms else None,
                }
            )
            self._save(db, decided)
            return decided

        return await self._db.awrite(work)

    async def supersede(self, tenant_id: str, review_id: str, reason: str) -> None:
        """Close an item whose facts changed under it. Nobody decided it."""
        item = await self.get(tenant_id, review_id)
        if item is None or item.status is not ReviewStatus.OPEN:
            return
        closed = item.model_copy(
            update={
                "status": ReviewStatus.EXPIRED,
                "decided_by": "policy:facts-changed",
                "decided_at": self._clock.now(),
                "note": reason,
            }
        )
        await self._db.awrite(lambda db: self._save(db, closed))

    async def approval_for(self, tenant_id: str, terms: LineTerms) -> Approval | None:
        """A person's recorded agreement to exactly these terms, if there is one."""
        rows = await self._db.aquery(
            "SELECT body FROM reviews WHERE tenant_id = ? AND status IN ('approved', 'modified')"
            " ORDER BY created_at DESC",
            (tenant_id,),
        )
        for (body,) in rows:
            item = self._load(body)
            if (item.po_number, item.line_id, item.approved_quantity, item.approved_price) == (
                terms.po_number,
                terms.line_id,
                terms.quantity,
                terms.unit_price,
            ):
                return Approval(
                    review_id=item.review_id,
                    reviewer=Principal(
                        principal_id=item.decided_by,
                        tenant_id=item.tenant_id,
                        role=item.decided_role,
                    ),
                    po_number=item.po_number,
                    line_id=item.line_id,
                    quantity=terms.quantity,
                    unit_price=terms.unit_price,
                )
        return None

    async def age(self, *, expire_after: int = 2) -> list[ReviewItem]:
        """Move late items up, then out. Returns what changed.

        The first deadline hands the item to a manager. After ``expire_after``
        deadlines it expires, which is a decision with a record and not a silence.
        """
        now = self._clock.now()

        def work(db: sqlite3.Connection) -> list[ReviewItem]:
            changed = []
            for (body,) in db.execute("SELECT body FROM reviews WHERE status = 'open'").fetchall():
                item = self._load(body)
                if item.due_at > now:
                    continue
                count = item.escalations + 1
                update: dict[str, Any] = {"escalations": count}
                if count >= expire_after:
                    update |= {
                        "status": ReviewStatus.EXPIRED,
                        "decided_by": "policy:review-ageing",
                        "decided_at": now,
                    }
                else:
                    update |= {"audience": "manager", "due_at": now + self._sla}
                item = item.model_copy(update=update)
                self._save(db, item)
                changed.append(item)
            return changed

        moved = await self._db.awrite(work)
        for item in moved:
            await self._tell("overdue" if item.status is ReviewStatus.OPEN else "expired", item)
        return moved

    async def stats(self, tenant_id: str) -> QueueStats:
        now = self._clock.now()
        items = await self.items(tenant_id)
        waiting = [i for i in items if i.status is ReviewStatus.OPEN]
        counts: dict[str, int] = {}
        for item in items:
            counts[item.status] = counts.get(item.status, 0) + 1
        ages = [(now - i.created_at).total_seconds() / 3600 for i in waiting]
        return QueueStats(
            open=len(waiting),
            overdue=sum(1 for i in waiting if i.due_at <= now),
            oldest_hours=round(max(ages, default=0.0), 2),
            by_status=counts,
        )

    async def erase_entity(self, tenant_id: str, entity_id: str) -> int:
        return await self._db.aexecute(
            "DELETE FROM reviews WHERE tenant_id = ? AND mentions(body, ?)", (tenant_id, entity_id)
        )

    async def mentions_entity(self, tenant_id: str, entity_id: str) -> bool:
        return bool(
            await self._db.aquery(
                "SELECT 1 FROM reviews WHERE tenant_id = ? AND mentions(body, ?) LIMIT 1",
                (tenant_id, entity_id),
            )
        )

    async def erase_runs(self, tenant_id: str, run_ids: Sequence[str]) -> int:
        return await self._db.aexecute(
            "DELETE FROM reviews WHERE tenant_id = ?"
            " AND run_id IN (SELECT value FROM json_each(?))",
            (tenant_id, json.dumps(list(run_ids))),
        )

    async def holds_runs(self, tenant_id: str, run_ids: Sequence[str]) -> bool:
        found = await self._db.aquery(
            "SELECT 1 FROM reviews WHERE tenant_id = ?"
            " AND run_id IN (SELECT value FROM json_each(?)) LIMIT 1",
            (tenant_id, json.dumps(list(run_ids))),
        )
        return bool(found)

    async def expire(self, tenant_id: str, before: datetime) -> int:
        return await self._db.aexecute(
            "DELETE FROM reviews WHERE tenant_id = ? AND status != 'open' AND created_at < ?",
            (tenant_id, before.isoformat()),
        )
