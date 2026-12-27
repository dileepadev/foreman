"""An append-only log in which every entry covers the one before it.

Changing entry *n* breaks every hash after it. That does not stop someone with
write access from rewriting the whole file, and it does not claim to. It makes a
quiet edit detectable.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO

from pydantic import BaseModel, ConfigDict

from foreman.core.jsonsafe import canonical_dumps, loads
from foreman.utils.clock import Clock, SystemClock

if sys.platform != "win32":
    import fcntl

__all__ = ["AuditEntry", "AuditLog", "ChainBroken", "payload_hash"]

GENESIS = "0" * 64


class ChainBroken(Exception):  # noqa: N818
    """The log was altered. ``index`` is the first entry that does not verify."""

    def __init__(self, index: int, reason: str) -> None:
        super().__init__(f"audit chain broken at entry {index}: {reason}")
        self.index = index


def payload_hash(payload: Any) -> str:
    """Audit entries hold a hash, so the log never becomes a second copy of the data."""
    return hashlib.sha256(canonical_dumps(payload).encode()).hexdigest()


class AuditEntry(BaseModel):
    model_config = ConfigDict(frozen=True)

    index: int
    timestamp: datetime
    tenant_id: str
    principal: str
    action: str
    decision: str
    reason: str = ""
    run_id: str = ""
    payload_hash: str = ""
    rule_version: str = ""
    prev_hash: str
    hash: str

    def expected_hash(self) -> str:
        body = self.model_dump(mode="json", exclude={"hash"})
        return hashlib.sha256(canonical_dumps(body).encode()).hexdigest()


def _check(entry: AuditEntry, position: int, previous: str) -> None:
    if entry.index != position:
        raise ChainBroken(position, "an entry is missing or out of order")
    if entry.prev_hash != previous:
        raise ChainBroken(position, "it does not follow the entry before it")
    if entry.hash != entry.expected_hash():
        raise ChainBroken(position, "its contents were changed")


@contextmanager
def _alone(handle: BinaryIO) -> Iterator[None]:
    """Hold the file against other processes. Where that is not possible, use one process."""
    if sys.platform == "win32":
        yield
    else:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


class AuditLog:
    """In memory by default; pass ``path`` to keep it on disk as JSONL."""

    def __init__(self, path: Path | None = None, clock: Clock | None = None) -> None:
        self._path = path
        self._clock = clock or SystemClock()
        self._entries: list[AuditEntry] = []
        self._lock = threading.Lock()
        self._read_to = 0
        if path and path.exists():
            with path.open("rb") as handle, _alone(handle):
                self._catch_up(handle)

    def record(
        self,
        *,
        tenant_id: str,
        principal: str,
        action: str,
        decision: str,
        reason: str = "",
        run_id: str = "",
        payload: Any = None,
        rule_version: str = "",
    ) -> AuditEntry:
        def entry_after(previous: str, index: int) -> AuditEntry:
            draft = AuditEntry(
                index=index,
                timestamp=self._clock.now(),
                tenant_id=tenant_id,
                principal=principal,
                action=action,
                decision=decision,
                reason=reason,
                run_id=run_id,
                payload_hash=payload_hash(payload) if payload is not None else "",
                rule_version=rule_version,
                prev_hash=previous,
                hash="",
            )
            return draft.model_copy(update={"hash": draft.expected_hash()})

        with self._lock:
            if self._path is None:
                entry = entry_after(self._last_hash, len(self._entries))
                self._entries.append(entry)
                return entry
            self._path.parent.mkdir(parents=True, exist_ok=True)
            # Another process may be writing to the same chain: a server beside a command
            # line, for one. Whoever holds the lock reads what it missed, then adds to it.
            with self._path.open("a+b") as handle, _alone(handle):
                self._catch_up(handle)
                entry = entry_after(self._last_hash, len(self._entries))
                handle.write(entry.model_dump_json().encode() + b"\n")
                handle.flush()
                os.fsync(handle.fileno())
                self._read_to = handle.tell()
                self._entries.append(entry)
            return entry

    @property
    def _last_hash(self) -> str:
        return self._entries[-1].hash if self._entries else GENESIS

    def _catch_up(self, handle: BinaryIO) -> None:
        """Take in entries written since the last look, checking each one."""
        handle.seek(self._read_to)
        for line in handle.read().splitlines():
            position = len(self._entries)
            try:
                entry = AuditEntry.model_validate(loads(line))
            except ValueError:
                raise ChainBroken(position, "it cannot be read") from None
            _check(entry, position, self._last_hash)
            self._entries.append(entry)
        self._read_to = handle.tell()

    async def arecord(self, **entry: Any) -> AuditEntry:
        """``record`` off the event loop, because it waits for the disk."""
        return await asyncio.to_thread(lambda: self.record(**entry))

    def verify(self) -> int:
        """Check the whole chain. Returns how many entries verified."""
        previous = GENESIS
        for position, entry in enumerate(self._entries):
            _check(entry, position, previous)
            previous = entry.hash
        return len(self._entries)

    def __iter__(self) -> Iterator[AuditEntry]:
        return iter(tuple(self._entries))

    def __bool__(self) -> bool:
        # An empty log is still a log. Without this, ``if audit:`` skips the first entry.
        return True

    def __len__(self) -> int:
        return len(self._entries)

    def find(self, **fields: str) -> list[AuditEntry]:
        return [e for e in self if all(getattr(e, k) == v for k, v in fields.items())]
