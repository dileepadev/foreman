"""Bounded, isolated concurrency.

Two guarantees: never more than ``limit`` at once, and one failure does not take
the others with it. The second turns "the run crashed" into "four lines confirmed,
one escalated".
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Sequence
from typing import Literal, TypeVar, overload

__all__ = ["bounded_gather"]

T = TypeVar("T")


@overload
async def bounded_gather[T](
    *awaitables: Awaitable[T],
    limit: int,
    return_exceptions: Literal[True],
    timeout: float | None = ...,
) -> list[T | Exception]: ...


@overload
async def bounded_gather[T](
    *awaitables: Awaitable[T],
    limit: int,
    return_exceptions: Literal[False] = ...,
    timeout: float | None = ...,
) -> list[T]: ...


async def bounded_gather[T](
    *awaitables: Awaitable[T],
    limit: int,
    return_exceptions: bool = False,
    timeout: float | None = None,
) -> Sequence[T | Exception]:
    """Await everything, at most ``limit`` at a time, keeping the input order.

    ``timeout`` applies to each item once it starts, not to its time in the queue.
    With ``return_exceptions=False`` the first failure cancels the rest.
    Cancellation always propagates; it is never turned into a result.
    """
    if limit < 1:
        _discard(awaitables)
        raise ValueError("limit must be at least 1")
    gate = asyncio.Semaphore(limit)
    started: set[int] = set()

    async def run(index: int, awaitable: Awaitable[T]) -> T | Exception:
        async with gate:
            started.add(index)
            try:
                async with asyncio.timeout(timeout):
                    return await awaitable
            except Exception as exc:
                if return_exceptions:
                    return exc
                raise

    tasks = [asyncio.ensure_future(run(i, a)) for i, a in enumerate(awaitables)]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        _discard([a for i, a in enumerate(awaitables) if i not in started])
        raise


def _discard[T](awaitables: Sequence[Awaitable[T]]) -> None:
    """Close coroutines that will never run, so Python does not warn about them."""
    for awaitable in awaitables:
        if asyncio.iscoroutine(awaitable):
            awaitable.close()
