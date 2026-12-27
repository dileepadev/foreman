"""Cursor iteration that cannot run for ever.

Cursors are opaque: compared for equality, never parsed. A server that repeats a
cursor, or never stops sending them, is a fault and fails as one. Returning the
pages collected so far would look like a complete answer.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from typing import TypeVar

from pydantic import BaseModel

from foreman.core.errors import PermanentError

__all__ = ["Page", "paginate"]

T = TypeVar("T")


class Page[T](BaseModel):
    items: Sequence[T]
    next_cursor: str | None = None


async def paginate[T](
    fetch: Callable[[str | None], Awaitable[Page[T]]], *, max_pages: int = 100
) -> AsyncIterator[T]:
    """Yield every item across every page."""
    cursor: str | None = None
    seen: set[str] = set()
    for _ in range(max_pages):
        page = await fetch(cursor)
        for item in page.items:
            yield item
        if page.next_cursor is None:
            return
        if page.next_cursor in seen:
            raise PermanentError("pagination loop: the server repeated a cursor")
        seen.add(page.next_cursor)
        cursor = page.next_cursor
    raise PermanentError(f"pagination did not finish within {max_pages} pages")
