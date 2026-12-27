"""One SQLite connection, used from async code without blocking it.

SQLite is in the standard library and needs no service, which is what lets a run
survive a restart on a machine with nothing else installed.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from foreman.utils.text import mentions

__all__ = ["Database"]


class Database:
    """A file, or memory when no path is given. Writes commit or leave no trace."""

    def __init__(self, path: Path | str | None = None) -> None:
        if path is not None:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = str(path) if path is not None else ":memory:"
        self._connection = sqlite3.connect(self.path, timeout=10, check_same_thread=False)
        self._connection.create_function("mentions", 2, mentions, deterministic=True)
        self._lock = threading.Lock()
        if path is not None:
            self._connection.execute("PRAGMA journal_mode=WAL")

    def script(self, sql: str) -> None:
        """Create tables. Called while a store is being built, before any request."""
        with self._lock, self._connection:
            self._connection.executescript(sql)

    def query(self, sql: str, args: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
        with self._lock:
            return self._connection.execute(sql, args).fetchall()

    def write[T](self, work: Callable[[sqlite3.Connection], T]) -> T:
        """Run ``work`` in one transaction. The write lock is taken at the start."""
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            return work(self._connection)

    async def aquery(self, sql: str, args: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
        return await asyncio.to_thread(self.query, sql, args)

    async def awrite[T](self, work: Callable[[sqlite3.Connection], T]) -> T:
        return await asyncio.to_thread(self.write, work)

    async def aexecute(self, sql: str, args: Sequence[Any] = ()) -> int:
        """One statement in its own transaction. Returns how many rows it changed."""
        return await self.awrite(lambda db: db.execute(sql, args).rowcount)

    def close(self) -> None:
        with self._lock:
            self._connection.close()
