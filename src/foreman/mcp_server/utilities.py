"""Cursors, tasks, and the questions a server may ask its client.

See ``docs/mcp.md`` sections 5 and 6.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import secrets
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from foreman.mcp_server.protocol import INVALID_PARAMS, RpcError, Session
from foreman.models.tenancy import Principal
from foreman.utils.clock import Clock, SystemClock

__all__ = ["TaskStore", "elicit", "page", "roots", "sample"]

PAGE_SIZE = 50
RELATED_TASK = "io.modelcontextprotocol/related-task"


# --- Pagination ----------------------------------------------------------------


def page[T](items: Sequence[T], cursor: Any, size: int = PAGE_SIZE) -> tuple[list[T], str | None]:
    """One page and the cursor for the next. A cursor we did not make is refused."""
    start = 0
    if cursor is not None:
        try:
            text = base64.urlsafe_b64decode(str(cursor).encode()).decode()
            if not text.startswith("at:"):
                raise ValueError(text)
            start = int(text.removeprefix("at:"))
        except (ValueError, binascii.Error):
            raise RpcError(INVALID_PARAMS, "unknown cursor") from None
    if not 0 <= start <= len(items):
        raise RpcError(INVALID_PARAMS, "unknown cursor")
    end = start + size
    following = base64.urlsafe_b64encode(f"at:{end}".encode()).decode()
    return list(items[start:end]), following if end < len(items) else None


# --- Tasks ---------------------------------------------------------------------


@dataclass
class _Task:
    task_id: str
    owner: tuple[str, str]
    created_at: datetime
    updated_at: datetime
    ttl: timedelta
    status: str = "working"
    message: str = ""
    result: dict[str, Any] | None = None
    error: RpcError | None = None
    worker: asyncio.Task[None] | None = None
    done: asyncio.Event = field(default_factory=asyncio.Event)

    def view(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "taskId": self.task_id,
            "status": self.status,
            "createdAt": self.created_at.isoformat(),
            "lastUpdatedAt": self.updated_at.isoformat(),
            "ttl": int(self.ttl.total_seconds() * 1000),
            "pollInterval": 500,
        }
        return body | ({"statusMessage": self.message} if self.message else {})


class TaskStore:
    """Work that outlives its request. The caller holds a handle and asks again.

    A task belongs to whoever started it. Anyone else is told it does not exist,
    which is also what they would be told if it did not.
    """

    def __init__(
        self,
        *,
        clock: Clock | None = None,
        max_ttl: timedelta = timedelta(hours=1),
        max_per_owner: int = 20,
    ) -> None:
        self._clock = clock or SystemClock()
        self._max_ttl = max_ttl
        self._max = max_per_owner
        self._tasks: dict[str, _Task] = {}

    @staticmethod
    def _owner(caller: Principal) -> tuple[str, str]:
        return caller.tenant_id, caller.principal_id

    def _expire(self) -> None:
        now = self._clock.now()
        for task in [t for t in self._tasks.values() if now - t.created_at > t.ttl]:
            if task.worker:
                task.worker.cancel()
            del self._tasks[task.task_id]

    def start(
        self,
        caller: Principal,
        work: Callable[[], Awaitable[dict[str, Any]]],
        *,
        ttl_ms: Any = None,
        changed: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> dict[str, Any]:
        self._expire()
        owner = self._owner(caller)
        if sum(t.owner == owner and not t.done.is_set() for t in self._tasks.values()) >= self._max:
            raise RpcError(INVALID_PARAMS, "too many tasks in progress")
        ttl = self._max_ttl
        if isinstance(ttl_ms, int) and not isinstance(ttl_ms, bool) and ttl_ms > 0:
            ttl = min(ttl, timedelta(milliseconds=ttl_ms))
        now = self._clock.now()
        # Unguessable, because on a shared transport the ID is all a stranger would need.
        task = _Task(f"task_{secrets.token_urlsafe(24)}", owner, now, now, ttl)
        self._tasks[task.task_id] = task

        async def run() -> None:
            try:
                task.result = await work()
                task.status = "failed" if task.result.get("isError") else "completed"
            except asyncio.CancelledError:
                task.status, task.message = "cancelled", "The task was cancelled by request."
            except RpcError as exc:
                task.status, task.error, task.message = "failed", exc, str(exc)
            except Exception:
                task.error = RpcError(-32603, "internal error")
                task.status, task.message = "failed", "internal error"
            task.updated_at = self._clock.now()
            task.done.set()
            await changed(task.view())

        task.worker = asyncio.create_task(run())
        return task.view()

    def _find(self, caller: Principal, task_id: Any) -> _Task:
        self._expire()
        task = self._tasks.get(str(task_id))
        if task is None or task.owner != self._owner(caller):
            raise RpcError(INVALID_PARAMS, "no such task")
        return task

    def get(self, caller: Principal, task_id: Any) -> dict[str, Any]:
        return self._find(caller, task_id).view()

    def list(self, caller: Principal, cursor: Any) -> dict[str, Any]:
        self._expire()
        mine = [t.view() for t in self._tasks.values() if t.owner == self._owner(caller)]
        shown, following = page(mine, cursor)
        return {"tasks": shown} | ({"nextCursor": following} if following else {})

    async def result(self, caller: Principal, task_id: Any) -> dict[str, Any]:
        """What the call would have returned. Waits until there is something to return."""
        task = self._find(caller, task_id)
        await task.done.wait()
        if task.error:
            raise task.error
        if task.result is None:
            raise RpcError(INVALID_PARAMS, "the task was cancelled, so it has no result")
        meta = {**task.result.get("_meta", {}), RELATED_TASK: {"taskId": task.task_id}}
        return {**task.result, "_meta": meta}

    async def cancel(self, caller: Principal, task_id: Any) -> dict[str, Any]:
        task = self._find(caller, task_id)
        if task.done.is_set() or task.worker is None:
            raise RpcError(INVALID_PARAMS, f"the task is already {task.status}")
        task.worker.cancel()
        await task.done.wait()
        return task.view()


# --- Asking the client ---------------------------------------------------------


async def sample(session: Session, prompt: str, *, system: str, max_tokens: int) -> str | None:
    """Have the client's model write something. ``None`` when it cannot or will not.

    The client pays and the client decides, so a refusal is an answer, not an error.
    """
    if not session.client_can("sampling"):
        return None
    try:
        answer = await session.request(
            "sampling/createMessage",
            {
                "messages": [{"role": "user", "content": {"type": "text", "text": prompt}}],
                "systemPrompt": system,
                "maxTokens": max_tokens,
            },
        )
    except (RpcError, TimeoutError):
        return None
    content = answer.get("content")
    parts = content if isinstance(content, list) else [content]
    texts = [p["text"] for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str)]
    return "\n".join(texts) or None


#: Field names no form may ask for. A server that asks for a password is phishing.
_FORBIDDEN = ("password", "passcode", "secret", "token", "api_key", "apikey", "credential", "pin")


async def elicit(session: Session, message: str, schema: dict[str, Any]) -> dict[str, Any] | None:
    """Ask the person at the client for a few plain fields. ``None`` when they decline."""
    for name, spec in schema.get("properties", {}).items():
        asked = f"{name} {spec.get('title', '')} {spec.get('description', '')}".casefold()
        if any(word in asked.replace("-", "_").split() for word in _FORBIDDEN) or any(
            word in name.casefold() for word in _FORBIDDEN if word != "pin"
        ):
            raise ValueError(f"a form may not ask for {name}")
    if not session.client_can("elicitation", "form"):
        return None
    try:
        answer = await session.request(
            "elicitation/create",
            {"mode": "form", "message": message, "requestedSchema": schema},
        )
    except (RpcError, TimeoutError):
        return None
    content = answer.get("content")
    if answer.get("action") != "accept" or not isinstance(content, dict):
        return None
    if any(name not in content for name in schema.get("required", [])):
        return None
    # Only what was asked for. Anything else the client sends is not part of the answer.
    return {k: v for k, v in content.items() if k in schema.get("properties", {})}


async def roots(session: Session) -> list[Path] | None:
    """The folders the client says we may use. ``None`` when it does not say."""
    if not session.client_can("roots"):
        return None
    if "roots" not in session.cache:
        answer = await session.request("roots/list", {})
        found = []
        for root in answer.get("roots", []):
            parsed = urlparse(str(root.get("uri", "")) if isinstance(root, dict) else "")
            if parsed.scheme == "file" and parsed.netloc in ("", "localhost"):
                found.append(Path(unquote(parsed.path)).resolve())
        session.cache["roots"] = found
    known: list[Path] = session.cache["roots"]
    return known
