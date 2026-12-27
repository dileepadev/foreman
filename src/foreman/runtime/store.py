"""Where runs live between steps, and across restarts."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from pydantic import BaseModel

from foreman.core.errors import ConflictError, NotFound
from foreman.core.jsonsafe import dumps, loads
from foreman.core.types import Money
from foreman.models.agent_state import AgentState, RunStatus, StopReason
from foreman.runtime.protocol import RunEvent
from foreman.utils.clock import Clock, SystemClock
from foreman.utils.sqlite import Database

__all__ = ["RunNotFound", "RunStore", "RunSummary"]


class RunNotFound(NotFound):
    pass


class RunSummary(BaseModel):
    run_id: str
    tenant_id: str
    po_number: str
    scenario: str | None
    status: RunStatus
    stop_reason: StopReason | None
    started_at: datetime
    updated_at: datetime
    cost_cents: Money
    #: RUNNING, and silent for longer than a step can take. Its process is gone.
    interrupted: bool = False


class RunStore:
    """Checkpoints and events in SQLite, so a run outlives the process that began it."""

    name = "run_history"

    def __init__(
        self,
        db: Database | None = None,
        *,
        clock: Clock | None = None,
        silent_after: timedelta = timedelta(minutes=5),
    ) -> None:
        self._db = db or Database()
        self._clock = clock or SystemClock()
        self._silent_after = silent_after
        self._changed: dict[str, asyncio.Event] = {}
        self._db.script(
            """
            CREATE TABLE IF NOT EXISTS runs (
                run_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, po_number TEXT NOT NULL,
                scenario TEXT, status TEXT NOT NULL, stop_reason TEXT, started_at TEXT NOT NULL,
                updated_at TEXT NOT NULL, cost_cents TEXT NOT NULL, revision INTEGER NOT NULL,
                body TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS runs_by_tenant ON runs (tenant_id, started_at);
            CREATE TABLE IF NOT EXISTS run_events (
                run_id TEXT NOT NULL, seq INTEGER NOT NULL, type TEXT NOT NULL,
                at TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY (run_id, seq)
            );
            """
        )

    async def save(self, state: AgentState) -> None:
        """Checkpoint. Refuses when another process has saved this run since it was read."""
        before, after = state.revision, state.revision + 1
        body = state.model_copy(update={"revision": after}).model_dump_json()
        now = self._clock.now().isoformat()
        row = (
            state.run_id,
            state.principal.tenant_id,
            state.po_number,
            state.scenario,
            state.status.value,
            state.stop_reason.value if state.stop_reason else None,
            state.started_at.isoformat(),
            now,
            str(state.cost_cents),
            after,
            body,
        )

        def work(db: sqlite3.Connection) -> bool:
            if before == 0:
                sql = "INSERT OR IGNORE INTO runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                return db.execute(sql, row).rowcount == 1
            changed = db.execute(
                "UPDATE runs SET status = ?, stop_reason = ?, updated_at = ?, cost_cents = ?,"
                " revision = ?, body = ? WHERE run_id = ? AND revision = ?",
                (row[4], row[5], now, row[8], after, body, state.run_id, before),
            )
            return changed.rowcount == 1

        if not await self._db.awrite(work):
            raise ConflictError(f"{state.run_id} was changed by another process")
        state.revision = after

    async def touch(self, run_id: str) -> None:
        """Note that somebody has just been at this run, so nobody picks it up at once."""
        await self._db.aexecute(
            "UPDATE runs SET updated_at = ? WHERE run_id = ?",
            (self._clock.now().isoformat(), run_id),
        )

    async def load(self, run_id: str, *, tenant_id: str | None = None) -> AgentState:
        """A run by ID. With a tenant, another tenant's run does not exist."""
        rows = await self._db.aquery("SELECT body, tenant_id FROM runs WHERE run_id = ?", (run_id,))
        if not rows or (tenant_id is not None and rows[0][1] != tenant_id):
            raise RunNotFound(f"no run {run_id}")
        return AgentState.model_validate(loads(rows[0][0]))

    async def runs(
        self,
        tenant_id: str | None = None,
        *,
        since: datetime | None = None,
        status: RunStatus | None = None,
        interrupted: bool = False,
        after: tuple[datetime, str] | None = None,
        limit: int = 100,
    ) -> list[RunSummary]:
        """Newest first. ``after`` is the last run already seen, so new ones shift nothing."""
        silent = self._clock.now() - self._silent_after
        where, args = ["1 = 1"], []
        for clause, value in (
            ("tenant_id = ?", tenant_id),
            ("started_at >= ?", since.isoformat() if since else None),
            ("status = ?", RunStatus.RUNNING.value if interrupted else status and status.value),
            # In the query, so a page full of healthy runs cannot hide a stopped one.
            ("updated_at < ?", silent.isoformat() if interrupted else None),
        ):
            if value is not None:
                where.append(clause)
                args.append(value)
        if after is not None:
            where.append("(started_at < ? OR (started_at = ? AND run_id > ?))")
            args += [after[0].isoformat(), after[0].isoformat(), after[1]]
        rows = await self._db.aquery(
            "SELECT run_id, tenant_id, po_number, scenario, status, stop_reason, started_at,"
            f" updated_at, cost_cents FROM runs WHERE {' AND '.join(where)}"
            " ORDER BY started_at DESC, run_id LIMIT ?",
            (*args, limit),
        )
        columns = [n for n in RunSummary.model_fields if n != "interrupted"]
        found = [RunSummary.model_validate(dict(zip(columns, r, strict=True))) for r in rows]
        for run in found:
            run.interrupted = run.status is RunStatus.RUNNING and run.updated_at < silent
        return found

    async def spent(self, tenant_id: str | None, *, since: datetime) -> tuple[int, Decimal]:
        """``(tokens, cost in cents)`` of a tenant's runs, or of everybody's."""
        where, args = "started_at >= ?", [since.isoformat()]
        if tenant_id is not None:
            where, args = f"{where} AND tenant_id = ?", [*args, tenant_id]
        rows = await self._db.aquery(
            f"SELECT json_extract(body, '$.tokens_used'), cost_cents FROM runs WHERE {where}", args
        )
        return sum(int(t or 0) for t, _ in rows), sum((Decimal(c) for _, c in rows), Decimal(0))

    # --- Events --------------------------------------------------------------

    async def append(self, run_id: str, type_: str, data: dict[str, Any]) -> RunEvent:
        at = self._clock.now()

        def work(db: sqlite3.Connection) -> int:
            seq = db.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM run_events WHERE run_id = ?", (run_id,)
            ).fetchone()[0]
            db.execute(
                "INSERT INTO run_events VALUES (?, ?, ?, ?, ?)",
                (run_id, seq, type_, at.isoformat(), dumps(data)),
            )
            return int(seq)

        seq = await self._db.awrite(work)
        waiting = self._changed.pop(run_id, None)
        if waiting:
            waiting.set()
        return RunEvent(run_id=run_id, seq=seq, type=type_, at=at, data=data)

    async def events(self, run_id: str, *, after: int = 0) -> list[RunEvent]:
        rows = await self._db.aquery(
            "SELECT seq, type, at, data FROM run_events WHERE run_id = ? AND seq > ? ORDER BY seq",
            (run_id, after),
        )
        return [
            RunEvent(run_id=run_id, seq=s, type=t, at=datetime.fromisoformat(a), data=loads(d))
            for s, t, a, d in rows
        ]

    async def follow(
        self, run_id: str, *, after: int = 0, poll_seconds: float = 1.0
    ) -> AsyncIterator[RunEvent]:
        """Every event so far, then each new one, until the run stops.

        Listeners in this process wake at once. The poll covers a run that another
        process is driving.
        """
        while True:
            signal = self._changed.setdefault(run_id, asyncio.Event())
            batch = await self.events(run_id, after=after)
            for event in batch:
                after = event.seq
                yield event
            if batch and batch[-1].is_last:
                return
            if not batch:
                try:
                    async with asyncio.timeout(poll_seconds):
                        await signal.wait()
                except TimeoutError:
                    continue

    # --- Forgetting ----------------------------------------------------------

    async def runs_mentioning(self, tenant_id: str, entity_id: str) -> list[str]:
        rows = await self._db.aquery(
            "SELECT run_id FROM runs WHERE tenant_id = ? AND (run_id = ? OR mentions(body, ?))",
            (tenant_id, entity_id, entity_id),
        )
        return [run_id for (run_id,) in rows]

    async def erase_entity(self, tenant_id: str, entity_id: str) -> int:
        def work(db: sqlite3.Connection) -> int:
            ids = db.execute(
                "SELECT run_id FROM runs WHERE tenant_id = ? AND (run_id = ? OR mentions(body, ?))",
                (tenant_id, entity_id, entity_id),
            ).fetchall()
            db.executemany("DELETE FROM run_events WHERE run_id = ?", ids)
            db.executemany("DELETE FROM runs WHERE run_id = ?", ids)
            return len(ids)

        return await self._db.awrite(work)

    async def mentions_entity(self, tenant_id: str, entity_id: str) -> bool:
        return bool(
            await self._db.aquery(
                "SELECT 1 FROM runs WHERE tenant_id = ? AND (run_id = ? OR mentions(body, ?))"
                " LIMIT 1",
                (tenant_id, entity_id, entity_id),
            )
        )

    async def expire(self, tenant_id: str, before: datetime) -> int:
        def work(db: sqlite3.Connection) -> int:
            ids = db.execute(
                "SELECT run_id FROM runs WHERE tenant_id = ? AND started_at < ?"
                " AND status NOT IN ('RUNNING', 'ESCALATED')",
                (tenant_id, before.isoformat()),
            ).fetchall()
            db.executemany("DELETE FROM run_events WHERE run_id = ?", ids)
            db.executemany("DELETE FROM runs WHERE run_id = ?", ids)
            return len(ids)

        return await self._db.awrite(work)
