"""Keeps the labels, and picks which finished runs a person should check.

A silent error is one nobody noticed, so it cannot be counted by waiting for
complaints. A fixed share of the runs that finished alone is checked by a person who
sees the documents and not the agent's reasoning.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Sequence
from datetime import datetime

from foreman.core.jsonsafe import loads
from foreman.models.labels import Label
from foreman.utils.sqlite import Database

__all__ = ["LabelStore", "sampled"]


def sampled(run_id: str, rate: float) -> bool:
    """Whether this run is in the sample. Fixed by its ID, so it cannot be avoided or chosen."""
    draw = int.from_bytes(hashlib.sha256(run_id.encode()).digest()[:8], "big") / 2**64
    return draw < rate


class LabelStore:
    name = "labels"

    def __init__(self, db: Database | None = None) -> None:
        self._db = db or Database()
        self._db.script(
            "CREATE TABLE IF NOT EXISTS labels (tenant_id TEXT, run_id TEXT, line_id TEXT,"
            " source TEXT, at TEXT, body TEXT NOT NULL,"
            " PRIMARY KEY (tenant_id, run_id, line_id, source))"
        )

    async def add(self, labels: Iterable[Label]) -> int:
        rows = [
            (
                x.tenant_id,
                x.run_id,
                x.line_id,
                x.source.value,
                x.at.isoformat(),
                x.model_dump_json(),
            )
            for x in labels
        ]
        await self._db.awrite(
            lambda db: db.executemany(
                "INSERT OR REPLACE INTO labels VALUES (?, ?, ?, ?, ?, ?)", rows
            )
        )
        return len(rows)

    async def all(self, tenant_id: str | None = None) -> list[Label]:
        sql, args = "SELECT body FROM labels", list[str]()
        if tenant_id is not None:
            sql, args = sql + " WHERE tenant_id = ?", [tenant_id]
        rows = await self._db.aquery(sql + " ORDER BY at, run_id, line_id", args)
        return [Label.model_validate(loads(body)) for (body,) in rows]

    async def unlabelled(self, tenant_id: str, run_ids: Sequence[str]) -> list[str]:
        """Which of these runs nobody has checked."""
        checked = {x.run_id for x in await self.all(tenant_id) if x.source != "golden"}
        return [r for r in run_ids if r not in checked]

    async def erase_entity(self, tenant_id: str, entity_id: str) -> int:
        return await self._db.aexecute(
            "DELETE FROM labels WHERE tenant_id = ? AND mentions(body, ?)", (tenant_id, entity_id)
        )

    async def mentions_entity(self, tenant_id: str, entity_id: str) -> bool:
        return bool(
            await self._db.aquery(
                "SELECT 1 FROM labels WHERE tenant_id = ? AND mentions(body, ?) LIMIT 1",
                (tenant_id, entity_id),
            )
        )

    async def erase_runs(self, tenant_id: str, run_ids: Sequence[str]) -> int:
        return await self._db.aexecute(
            "DELETE FROM labels WHERE tenant_id = ? AND run_id IN (SELECT value FROM json_each(?))",
            (tenant_id, json.dumps(list(run_ids))),
        )

    async def holds_runs(self, tenant_id: str, run_ids: Sequence[str]) -> bool:
        found = await self._db.aquery(
            "SELECT 1 FROM labels WHERE tenant_id = ?"
            " AND run_id IN (SELECT value FROM json_each(?)) LIMIT 1",
            (tenant_id, json.dumps(list(run_ids))),
        )
        return bool(found)

    async def expire(self, tenant_id: str, before: datetime) -> int:
        return await self._db.aexecute(
            "DELETE FROM labels WHERE tenant_id = ? AND at < ?", (tenant_id, before.isoformat())
        )
