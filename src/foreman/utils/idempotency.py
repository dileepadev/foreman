"""Exactly-once writes.

The case this exists for: a write succeeded, the reply was lost, and the caller
tried again. The key is computed from the business payload, so the second attempt
carries the same key and is recognised as the same write, even from a new process.

See ``docs/integration.md`` section 6.
"""

from __future__ import annotations

import asyncio
import hashlib
import sqlite3
import unicodedata
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, Protocol
from weakref import WeakValueDictionary

from pydantic import BaseModel

from foreman.core.errors import ToolError
from foreman.core.jsonsafe import canonical_dumps, dumps, loads
from foreman.utils.clock import Clock, SystemClock

__all__ = [
    "DEFAULT_BUCKET",
    "DedupeStore",
    "InMemoryDedupeStore",
    "SqliteDedupeStore",
    "candidate_keys",
    "idempotency_key",
    "normalise",
    "run_once",
]

DEFAULT_BUCKET = timedelta(hours=1)


def normalise(value: Any) -> Any:
    """Reduce equal payloads to identical ones.

    ``10``, ``Decimal("10")`` and ``Decimal("10.00")`` are the same quantity, and
    two spellings of the same text are the same text. Getting this wrong writes
    twice without telling anyone, so property tests cover it.
    """
    match value:
        case bool() | None:
            return value
        case int() | Decimal():
            number = Decimal(value)
            return f"n:{format(number.normalize(), 'f') if number else '0'}"
        case float():
            raise TypeError("a float has no canonical form; use Decimal")
        case Enum():
            return normalise(value.value)
        case str():
            return "s:" + " ".join(unicodedata.normalize("NFC", value).split())
        case datetime():
            return "t:" + value.astimezone(UTC).isoformat()
        case date():
            return "d:" + value.isoformat()
        case BaseModel():
            return normalise(value.model_dump())
        case Mapping():
            return {str(k): normalise(v) for k, v in value.items()}
        case set() | frozenset():
            return sorted((normalise(v) for v in value), key=canonical_dumps)
        case Sequence():
            return [normalise(v) for v in value]
        case _:
            raise TypeError(f"cannot normalise {type(value).__name__}")


def _bucket(at: datetime, bucket: timedelta) -> int:
    return int(at.timestamp() // bucket.total_seconds())


def _digest(tenant: str, operation: str, identity: str, payload: Any, bucket: int) -> str:
    # A JSON list, so "a|b" + "c" and "a" + "b|c" cannot collide.
    material = canonical_dumps([tenant, operation, identity, normalise(payload), bucket])
    return hashlib.sha256(material.encode()).hexdigest()


def idempotency_key(
    *,
    tenant: str,
    operation: str,
    business_identity: str,
    payload: Any,
    at: datetime,
    bucket: timedelta = DEFAULT_BUCKET,
) -> str:
    """``sha256(tenant, operation, identity, normalised payload, time bucket)``.

    The bucket bounds the window. Without it, a legitimate identical write six
    months later would be swallowed.
    """
    return _digest(tenant, operation, business_identity, payload, _bucket(at, bucket))


def candidate_keys(
    *,
    tenant: str,
    operation: str,
    business_identity: str,
    payload: Any,
    at: datetime,
    bucket: timedelta = DEFAULT_BUCKET,
) -> tuple[str, str]:
    """The key for this bucket and for the one before.

    A retry can cross a bucket boundary: written at 09:59, retried at 10:00.
    Checking both keys closes that gap.
    """
    index = _bucket(at, bucket)
    return (
        _digest(tenant, operation, business_identity, payload, index),
        _digest(tenant, operation, business_identity, payload, index - 1),
    )


class DedupeStore(Protocol):
    async def get(self, key: str) -> dict[str, Any] | None: ...
    async def put(self, key: str, result: dict[str, Any]) -> None: ...
    def lock(self, key: str) -> asyncio.Lock: ...


class _Locks:
    """One lock per key, so two copies of the same write wait for each other."""

    def __init__(self) -> None:
        # A lock lives as long as somebody holds it or waits for it.
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    def lock(self, key: str) -> asyncio.Lock:
        return self._locks.setdefault(key, asyncio.Lock())


class InMemoryDedupeStore(_Locks):
    def __init__(self, *, ttl: timedelta = timedelta(days=2), clock: Clock | None = None) -> None:
        super().__init__()
        self._ttl = ttl
        self._clock = clock or SystemClock()
        self._entries: dict[str, tuple[datetime, dict[str, Any]]] = {}

    async def get(self, key: str) -> dict[str, Any] | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        stored_at, result = entry
        if self._clock.now() - stored_at > self._ttl:
            del self._entries[key]
            return None
        return result

    async def put(self, key: str, result: dict[str, Any]) -> None:
        self._entries.setdefault(key, (self._clock.now(), result))


class SqliteDedupeStore(_Locks):
    """The same contract, surviving a restart."""

    def __init__(
        self, path: Path | str, *, ttl: timedelta = timedelta(days=2), clock: Clock | None = None
    ) -> None:
        super().__init__()
        self._path = str(path)
        self._ttl = ttl
        self._clock = clock or SystemClock()
        with closing(self._connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS idempotency"
                " (key TEXT PRIMARY KEY, stored_at TEXT NOT NULL, result TEXT NOT NULL)"
            )
            db.execute("CREATE INDEX IF NOT EXISTS idempotency_by_age ON idempotency (stored_at)")

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._path, timeout=10)

    async def get(self, key: str) -> dict[str, Any] | None:
        def read() -> dict[str, Any] | None:
            with closing(self._connect()) as db:
                row = db.execute(
                    "SELECT stored_at, result FROM idempotency WHERE key = ?", (key,)
                ).fetchone()
            if row is None or self._clock.now() - datetime.fromisoformat(row[0]) > self._ttl:
                return None
            result: dict[str, Any] = loads(row[1])
            return result

        return await asyncio.to_thread(read)

    async def put(self, key: str, result: dict[str, Any]) -> None:
        now = self._clock.now()

        def write() -> None:
            with closing(self._connect()) as db, db:
                # A result holds an order number, so it does not outlive its use.
                db.execute(
                    "DELETE FROM idempotency WHERE stored_at < ?", ((now - self._ttl).isoformat(),)
                )
                db.execute(
                    "INSERT OR IGNORE INTO idempotency VALUES (?, ?, ?)",
                    (key, now.isoformat(), dumps(result)),
                )

        await asyncio.to_thread(write)


async def run_once(
    store: DedupeStore,
    keys: Sequence[str],
    operation: Callable[[], Awaitable[dict[str, Any]]],
    *,
    fingerprint: str = "",
) -> tuple[dict[str, Any], bool]:
    """Run a write unless one of its keys already has a result.

    ``fingerprint`` says which write a key stands for. A key that comes back with a
    different one is refused: returning the first result would tell the caller that
    something was written when it was not.

    Returns the result and whether it was replayed. A failure is not stored: the
    write may or may not have landed, and only the receiving system can say, so
    the retry sends the same key and lets it answer.
    """
    primary = keys[0]
    async with store.lock(primary):
        for key in keys:
            earlier = await store.get(key)
            if earlier is not None:
                if earlier["for"] != fingerprint:
                    raise ToolError(
                        "this idempotency key was already used for a different write",
                        error_type="precondition",
                        suggestion="Use a new key for a new write.",
                    )
                return earlier["result"], True
        # As JSON from the start, so a replay cannot be told from the first answer.
        result: dict[str, Any] = loads(dumps(await operation()))
        await store.put(primary, {"for": fingerprint, "result": result})
        return result, False
