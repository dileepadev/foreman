"""Defences for tools that somebody else wrote.

A tool's description is read by the model, so it is an instruction channel whoever
controls it. And a server may change a tool after it was approved. Definitions are
therefore pinned when first seen, and a description never reaches the model as
anything but quoted data.

See ``docs/mcp.md`` section 9.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Mapping
from enum import StrEnum
from typing import Any

from foreman.core.jsonsafe import canonical_dumps
from foreman.security.injection import InjectionFlag, delimit, scan
from foreman.utils.clock import Clock, SystemClock
from foreman.utils.sqlite import Database

__all__ = ["PinStatus", "ToolPins", "definition_hash", "inspect_description", "quoted_description"]

#: What a tool promises. Anything else a server sends about it is decoration.
_PINNED = ("name", "description", "inputSchema", "outputSchema", "annotations")


def definition_hash(tool: Mapping[str, Any]) -> str:
    kept = {k: tool[k] for k in _PINNED if tool.get(k) is not None}
    return hashlib.sha256(canonical_dumps(kept).encode()).hexdigest()


def inspect_description(tool: Mapping[str, Any]) -> list[InjectionFlag]:
    """Look for orders hidden in anything about a tool that a model would read."""
    return scan(canonical_dumps([tool.get("description"), tool.get("inputSchema")]))


def quoted_description(server: str, tool: Mapping[str, Any]) -> str:
    return delimit(str(tool.get("description") or "")[:1000], f"mcp://{server}/{tool['name']}")


class PinStatus(StrEnum):
    NEW = "new"
    SAME = "same"
    CHANGED = "changed"


class ToolPins:
    """The definition each tool had when a person last accepted it."""

    def __init__(self, db: Database, clock: Clock | None = None) -> None:
        self._db = db
        self._clock = clock or SystemClock()
        db.script(
            "CREATE TABLE IF NOT EXISTS tool_pins (server TEXT, tool TEXT, hash TEXT NOT NULL,"
            " accepted_by TEXT NOT NULL, accepted_at TEXT NOT NULL, PRIMARY KEY (server, tool))"
        )

    async def check(self, server: str, tool: Mapping[str, Any]) -> PinStatus:
        """Compare with the pin. The first sight of a tool pins it."""
        found = definition_hash(tool)

        def work(db: sqlite3.Connection) -> PinStatus:
            row = db.execute(
                "SELECT hash FROM tool_pins WHERE server = ? AND tool = ?", (server, tool["name"])
            ).fetchone()
            if row is None:
                self._write(db, server, tool["name"], found, "first-use")
                return PinStatus.NEW
            return PinStatus.SAME if row[0] == found else PinStatus.CHANGED

        return await self._db.awrite(work)

    async def accept(self, server: str, tool: Mapping[str, Any], *, by: str) -> None:
        """A person has read the new definition and agrees to it."""
        found = definition_hash(tool)
        await self._db.awrite(lambda db: self._write(db, server, tool["name"], found, by))

    def _write(self, db: sqlite3.Connection, server: str, tool: str, found: str, by: str) -> None:
        db.execute(
            "INSERT OR REPLACE INTO tool_pins VALUES (?, ?, ?, ?, ?)",
            (server, tool, found, by, self._clock.now().isoformat()),
        )
