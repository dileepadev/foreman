"""Switches an operator can throw while the system is running.

They live in the database, not in the process, so a command on the terminal stops
a service that is already serving. They are read on every dispatch.

See ``docs/runbook.md`` section 5.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict

from foreman.governance.audit import AuditLog
from foreman.utils.clock import Clock, SystemClock
from foreman.utils.sqlite import Database

__all__ = ["HOSTED", "WRITES", "Controls", "Switch"]

#: The switch that puts every run in read-only mode. Work is escalated, not lost.
WRITES = "writes"
#: The switch that keeps every call on this machine. Runs go on with a local model.
HOSTED = "hosted-models"


class Switch(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    changed_by: str
    changed_at: datetime


class Controls:
    """Everything starts enabled. A row means something has been switched off."""

    def __init__(
        self,
        db: Database | None = None,
        *,
        audit: AuditLog | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._db = db or Database()
        self._audit = audit
        self._clock = clock or SystemClock()
        self._db.script(
            "CREATE TABLE IF NOT EXISTS switched_off"
            " (name TEXT PRIMARY KEY, changed_by TEXT NOT NULL, changed_at TEXT NOT NULL)"
        )

    async def disable(self, name: str, by: str) -> None:
        now = self._clock.now().isoformat()
        await self._db.aexecute(
            "INSERT OR REPLACE INTO switched_off VALUES (?, ?, ?)", (name, by, now)
        )
        await self._record(name, by, "disabled")

    async def enable(self, name: str, by: str) -> None:
        await self._db.aexecute("DELETE FROM switched_off WHERE name = ?", (name,))
        await self._record(name, by, "enabled")

    async def is_off(self, name: str) -> bool:
        return bool(await self._db.aquery("SELECT 1 FROM switched_off WHERE name = ?", (name,)))

    async def off(self) -> list[Switch]:
        rows = await self._db.aquery("SELECT name, changed_by, changed_at FROM switched_off")
        return [
            Switch(name=n, changed_by=by, changed_at=datetime.fromisoformat(at))
            for n, by, at in sorted(rows)
        ]

    async def _record(self, name: str, by: str, decision: str) -> None:
        if self._audit is not None:
            await self._audit.arecord(
                tenant_id="*", principal=by, action=f"switch:{name}", decision=decision
            )
