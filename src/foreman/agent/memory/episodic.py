"""What happened before with this supplier, as counts and never as text.

It informs and it does not decide. Only typed values can be stored, so nothing a
document said can come back in a later run dressed as trusted history.

See ``docs/memory.md`` section 5.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from foreman.core.types import Money
from foreman.models.agent_state import LineStatus
from foreman.models.decisions import Outcome
from foreman.utils.clock import Clock, SystemClock
from foreman.utils.sqlite import Database

__all__ = ["Episode", "EpisodicMemory"]

_TENANT = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_IDENTIFIER = r"^[A-Za-z0-9][A-Za-z0-9_./-]{0,63}$"


class Episode(BaseModel):
    """One line of one past run. Every field is a number, a date, an enum or an ID."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str = Field(pattern=_IDENTIFIER)
    supplier_id: str = Field(pattern=_IDENTIFIER)
    line_id: str = Field(pattern=_IDENTIFIER)
    outcome: Outcome
    status: LineStatus
    price_variance: Money = Decimal(0)
    slip_days: int = 0
    at: datetime


class EpisodicMemory:
    """One table per tenant. A query names its tenant's table or finds nothing."""

    name = "episodic"

    def __init__(
        self,
        db: Database | None = None,
        *,
        clock: Clock | None = None,
        retention: timedelta = timedelta(days=180),
    ) -> None:
        self._db = db or Database()
        self._clock = clock or SystemClock()
        self._retention = retention

    @staticmethod
    def _table(tenant_id: str) -> str:
        # A table name cannot be a bound parameter, so it is checked instead.
        if not _TENANT.match(tenant_id):
            raise ValueError("unsafe tenant id")
        return f'"episodes_{tenant_id}"'

    async def _exists(self, tenant_id: str) -> bool:
        return bool(
            await self._db.aquery(
                "SELECT 1 FROM sqlite_master WHERE name = ?", (self._table(tenant_id).strip('"'),)
            )
        )

    async def remember(self, tenant_id: str, episodes: Sequence[Episode]) -> None:
        table = self._table(tenant_id)
        await self._db.aexecute(
            f"CREATE TABLE IF NOT EXISTS {table} (run_id TEXT, line_id TEXT, supplier_id TEXT,"
            " outcome TEXT, status TEXT, price_variance TEXT, slip_days INTEGER, at TEXT,"
            " PRIMARY KEY (run_id, line_id))"
        )
        for e in episodes:
            await self._db.aexecute(
                f"INSERT OR REPLACE INTO {table} VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    e.run_id,
                    e.line_id,
                    e.supplier_id,
                    e.outcome,
                    e.status,
                    str(e.price_variance),
                    e.slip_days,
                    e.at.isoformat(),
                ),
            )

    async def note(self, tenant_id: str, supplier_id: str) -> str:
        """One sentence of counts for the window, or nothing when there is no history."""
        if not await self._exists(tenant_id):
            return ""
        since = (self._clock.now() - self._retention).isoformat()
        rows = await self._db.aquery(
            f"SELECT outcome, status, slip_days, run_id FROM {self._table(tenant_id)}"
            " WHERE supplier_id = ? AND at >= ?",
            (supplier_id, since),
        )
        if not rows:
            return ""
        late = sum(1 for _, _, slip, _ in rows if slip > 0)
        asked = sum(1 for outcome, _, _, _ in rows if Outcome(outcome).needs_human)
        rejected = sum(1 for _, status, _, _ in rows if status == LineStatus.REJECTED)
        return (
            f"In the last {self._retention.days} days this supplier confirmed {len(rows)} lines "
            f"over {len({r[3] for r in rows})} runs: {late} late, {asked} needed a person, "
            f"{rejected} rejected. For context only. It does not change a decision."
        )

    async def erase_entity(self, tenant_id: str, entity_id: str) -> int:
        if not await self._exists(tenant_id):
            return 0
        return await self._db.aexecute(
            f"DELETE FROM {self._table(tenant_id)} WHERE supplier_id = ? OR run_id = ?",
            (entity_id, entity_id),
        )

    async def mentions_entity(self, tenant_id: str, entity_id: str) -> bool:
        if not await self._exists(tenant_id):
            return False
        return bool(
            await self._db.aquery(
                f"SELECT 1 FROM {self._table(tenant_id)}"
                " WHERE supplier_id = ? OR run_id = ? LIMIT 1",
                (entity_id, entity_id),
            )
        )

    async def expire(self, tenant_id: str, before: datetime) -> int:
        if not await self._exists(tenant_id):
            return 0
        return await self._db.aexecute(
            f"DELETE FROM {self._table(tenant_id)} WHERE at < ?",
            (before.isoformat(),),
        )
