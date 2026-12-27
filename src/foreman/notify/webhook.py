"""Tells another system that a line needs a person, with what they need to decide.

Every notice is written down before it is sent. A crash, or a receiver that is down,
delays it and does not lose it. It may therefore arrive twice, so it carries an ID.

The receiver checks ``Foreman-Signature`` with :func:`foreman.utils.signing.verify_webhook`.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import uuid
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, SecretStr

from foreman.core.jsonsafe import dumps
from foreman.governance.audit import AuditLog
from foreman.models.review import ReviewItem
from foreman.security.privacy import Redactor
from foreman.utils.clock import Clock, SystemClock
from foreman.utils.signing import sign_webhook
from foreman.utils.sqlite import Database

__all__ = ["SIGNATURE_HEADER", "DeliveryReport", "WebhookNotifier"]

SIGNATURE_HEADER = "Foreman-Signature"
#: How long to wait after each failed attempt. After the last one, a person is told.
_WAITS = (5, 30, 120, 600, 3600, 21_600)


class DeliveryReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    delivered: int = 0
    waiting: int = 0
    given_up: int = 0


class WebhookNotifier:
    name = "notices"

    def __init__(
        self,
        url: str,
        secret: SecretStr,
        *,
        db: Database | None = None,
        clock: Clock | None = None,
        redactor: Redactor | None = None,
        audit: AuditLog | None = None,
        client: Callable[[], httpx.AsyncClient] | None = None,
    ) -> None:
        self._url = url
        self._secret = secret.get_secret_value().encode()
        self._db = db or Database()
        self._clock = clock or SystemClock()
        self._redactor = redactor or Redactor()
        self._audit = audit
        # Redirects are not followed: the address was chosen, and a redirect was not.
        self._client = client or (lambda: httpx.AsyncClient(timeout=10, follow_redirects=False))
        self._sending = asyncio.Lock()
        self._db.script(
            """
            CREATE TABLE IF NOT EXISTS notices (
                notice_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, body TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0, due_at TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'waiting', last_error TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS notices_due ON notices (state, due_at);
            """
        )

    async def review_changed(self, event: str, item: ReviewItem) -> None:
        """Write down a notice about a review. Sending it happens later."""
        now = self._clock.now()
        notice_id = f"evt_{uuid.uuid4().hex}"
        body = dumps(
            {
                "id": notice_id,
                "type": f"review.{event}",
                "created_at": now,
                "tenant_id": item.tenant_id,
                "review": self._redactor.value(_view(item)),
            }
        )
        await self._db.aexecute(
            "INSERT INTO notices (notice_id, tenant_id, body, due_at) VALUES (?, ?, ?, ?)",
            (notice_id, item.tenant_id, body, now.isoformat()),
        )

    async def deliver_due(self, limit: int = 100) -> DeliveryReport:
        """Send what is waiting. Safe to call as often as you like."""
        async with self._sending:
            rows = await self._db.aquery(
                "SELECT notice_id, tenant_id, body, attempts FROM notices"
                " WHERE state = 'waiting' AND due_at <= ? ORDER BY due_at LIMIT ?",
                (self._clock.now().isoformat(), limit),
            )
            counts = {"delivered": 0, "waiting": 0, "given_up": 0}
            if rows:
                async with self._client() as client:
                    for notice_id, tenant_id, body, attempts in rows:
                        problem = await self._send(client, notice_id, body)
                        state = await self._settle(notice_id, tenant_id, attempts + 1, problem)
                        counts[state] += 1
            return DeliveryReport(**counts)

    async def _send(self, client: httpx.AsyncClient, notice_id: str, body: str) -> str:
        """What went wrong, or an empty string."""
        payload = body.encode()
        try:
            response = await client.post(
                self._url,
                content=payload,
                headers={
                    "content-type": "application/json",
                    "idempotency-key": notice_id,
                    # Signed when it is sent. An old signature would be refused as a replay.
                    SIGNATURE_HEADER: sign_webhook(self._secret, payload, self._clock.now()),
                },
            )
        except httpx.HTTPError as exc:
            return type(exc).__name__
        return "" if response.is_success else f"HTTP {response.status_code}"

    async def _settle(self, notice_id: str, tenant_id: str, attempts: int, problem: str) -> str:
        if not problem:
            state, due = "delivered", self._clock.now()
        elif attempts > len(_WAITS):
            state, due = "given_up", self._clock.now()
        else:
            state = "waiting"
            due = self._clock.now() + timedelta(seconds=_WAITS[attempts - 1])
        await self._db.aexecute(
            "UPDATE notices SET state = ?, attempts = ?, due_at = ?, last_error = ?"
            " WHERE notice_id = ?",
            (state, attempts, due.isoformat(), problem, notice_id),
        )
        if state != "waiting" and self._audit is not None:
            await self._audit.arecord(
                tenant_id=tenant_id,
                principal="system",
                action="notify:webhook",
                decision=state,
                reason=problem or f"after {attempts} attempts",
                payload=notice_id,
            )
        return state

    # --- Forgetting ------------------------------------------------------------------

    async def erase_entity(self, tenant_id: str, entity_id: str) -> int:
        return await self._db.aexecute(
            "DELETE FROM notices WHERE tenant_id = ? AND mentions(body, ?)", (tenant_id, entity_id)
        )

    async def mentions_entity(self, tenant_id: str, entity_id: str) -> bool:
        return bool(
            await self._db.aquery(
                "SELECT 1 FROM notices WHERE tenant_id = ? AND mentions(body, ?) LIMIT 1",
                (tenant_id, entity_id),
            )
        )

    async def erase_runs(self, tenant_id: str, run_ids: Sequence[str]) -> int:
        return await self._db.aexecute(
            "DELETE FROM notices WHERE tenant_id = ?"
            " AND json_extract(body, '$.review.run_id') IN (SELECT value FROM json_each(?))",
            (tenant_id, json.dumps(list(run_ids))),
        )

    async def holds_runs(self, tenant_id: str, run_ids: Sequence[str]) -> bool:
        found = await self._db.aquery(
            "SELECT 1 FROM notices WHERE tenant_id = ? AND json_extract(body, '$.review.run_id')"
            " IN (SELECT value FROM json_each(?)) LIMIT 1",
            (tenant_id, json.dumps(list(run_ids))),
        )
        return bool(found)

    async def expire(self, tenant_id: str, before: datetime) -> int:
        def work(db: sqlite3.Connection) -> int:
            return db.execute(
                "DELETE FROM notices WHERE tenant_id = ? AND state != 'waiting' AND due_at < ?",
                (tenant_id, before.isoformat()),
            ).rowcount

        return await self._db.awrite(work)


def _view(item: ReviewItem) -> dict[str, Any]:
    """The comparison and the rule. Enough to decide on, and nothing to act with."""
    diff = item.diff
    return {
        "review_id": item.review_id,
        "run_id": item.run_id,
        "po_number": item.po_number,
        "line_id": item.line_id,
        "audience": item.audience,
        "summary": item.summary,
        "due_at": item.due_at,
        "rule": diff.rule,
        "currency": diff.currency,
        "changes": [
            {"field": name, "expected": expected, "confirmed": confirmed}
            for name, expected, confirmed in diff.changes()
        ],
        "impact": diff.impact,
        "source_uri": diff.source_uri,
        "source_region": diff.source_region,
    }
