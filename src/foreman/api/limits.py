"""How much one caller may ask for, and what happens when everybody asks at once.

A queue without a limit does not fix overload. It delays the crash until it is full of
work nobody is waiting for any more. So this one is short, and says when to come back.

See ``docs/scalability.md`` sections 4 and 5.
"""

from __future__ import annotations

import asyncio
import math
from collections import Counter, OrderedDict, deque
from collections.abc import Awaitable, Callable
from decimal import Decimal

from foreman.core.errors import ForemanError
from foreman.runtime.store import RunStore
from foreman.utils.clock import Clock, SystemClock
from foreman.utils.ratelimit import TokenBucket

__all__ = ["DailyQuota", "Refused", "RequestLimiter", "RunQueue"]


class Refused(ForemanError):  # noqa: N818
    """Not now. ``retry_after`` is a guess with a reason behind it, when there is one."""

    def __init__(self, message: str, *, status: int, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = None if retry_after is None else max(1, math.ceil(retry_after))


class RequestLimiter:
    """So many requests a minute for each caller, with room for a burst."""

    MAX_CALLERS = 10_000

    def __init__(self, per_minute: int, clock: Clock | None = None) -> None:
        self._per_minute = per_minute
        self._clock = clock or SystemClock()
        self._buckets: OrderedDict[str, TokenBucket] = OrderedDict()

    def check(self, caller: str) -> None:
        bucket = self._buckets.get(caller)
        if bucket is None:
            burst = max(1, self._per_minute // 4)
            bucket = TokenBucket(self._per_minute / 60, burst, self._clock)
            self._buckets[caller] = bucket
            if len(self._buckets) > self.MAX_CALLERS:
                self._buckets.popitem(last=False)
        self._buckets.move_to_end(caller)
        if wait := bucket.try_acquire():
            raise Refused("too many requests", status=429, retry_after=wait)


class DailyQuota:
    """What a tenant may spend in a day, counted from the runs themselves."""

    def __init__(
        self,
        store: RunStore,
        *,
        max_tokens: int,
        max_cost_cents: int,
        clock: Clock | None = None,
    ) -> None:
        self._store = store
        self._max_tokens = max_tokens
        self._max_cost = Decimal(max_cost_cents)
        self._clock = clock or SystemClock()

    async def check(self, tenant_id: str) -> None:
        now = self._clock.now()
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        tokens, cost = await self._store.spent(tenant_id, since=midnight)
        # Strictly under, so a quota of nothing means nothing. Zero cost is not a spend,
        # or a tenant using free models would be refused for reaching it.
        if tokens >= self._max_tokens or (cost > 0 and cost >= self._max_cost):
            left = 86_400 - (now - midnight).total_seconds()
            raise Refused("today's allowance is spent", status=402, retry_after=left)


class RunQueue:
    """Runs in progress and runs waiting for a place, with a limit on both."""

    def __init__(
        self,
        *,
        max_running: int,
        max_per_tenant: int,
        max_queued: int,
        clock: Clock | None = None,
    ) -> None:
        self._max_running = max_running
        self._max_per_tenant = max_per_tenant
        self._max_queued = max_queued
        self._clock = clock or SystemClock()
        self._places = asyncio.Semaphore(max_running)
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._tenants: Counter[str] = Counter()
        self._running = 0
        self._finished: deque[float] = deque(maxlen=50)

    @property
    def running(self) -> int:
        return self._running

    @property
    def queued(self) -> int:
        return len(self._tasks) - self._running

    def __contains__(self, run_id: str) -> bool:
        return run_id in self._tasks

    def admit(self, tenant_id: str) -> None:
        """Raise when there is no room. Called before anything is stored for the run."""
        if self._tenants[tenant_id] >= self._max_per_tenant:
            raise Refused(
                f"{self._max_per_tenant} runs are already in progress for this tenant",
                status=429,
                retry_after=self._wait_for(1),
            )
        if len(self._tasks) >= self._max_running + self._max_queued:
            raise Refused(
                "every place is taken and the queue is full",
                status=503,
                retry_after=self._wait_for(self.queued),
            )

    def submit(self, tenant_id: str, run_id: str, work: Callable[[], Awaitable[object]]) -> None:
        """Start ``work`` when a place is free. It belongs to the queue, not to a request."""
        if run_id in self._tasks:
            return
        self._tenants[tenant_id] += 1

        async def go() -> None:
            async with self._places:
                self._running += 1
                try:
                    await work()
                finally:
                    self._running -= 1
                    self._finished.append(self._clock.monotonic())

        task = asyncio.create_task(go(), name=run_id)
        self._tasks[run_id] = task

        def done(finished: asyncio.Task[None]) -> None:
            self._tasks.pop(run_id, None)
            self._tenants[tenant_id] -= 1
            if not self._tenants[tenant_id]:
                del self._tenants[tenant_id]
            if not finished.cancelled():
                finished.exception()  # Looked at, so it is not reported as forgotten.

        task.add_done_callback(done)

    def _wait_for(self, ahead: int) -> float:
        """How long until ``ahead`` more runs finish, at the rate they have been finishing."""
        if len(self._finished) < 2:
            return 5.0
        span = self._clock.monotonic() - self._finished[0]
        rate = len(self._finished) / span if span > 0 else 1.0
        return min(300.0, max(1, ahead) / rate)

    async def cancel(self, run_id: str) -> bool:
        """Stop a run. False when it is not one of ours."""
        task = self._tasks.get(run_id)
        if task is None:
            return False
        task.cancel()
        await asyncio.wait([task], timeout=10)
        return True

    async def drain(self, grace_seconds: float = 10.0) -> list[str]:
        """Let work finish, for a while. Returns the runs that did not."""
        if self._tasks:
            await asyncio.wait(list(self._tasks.values()), timeout=grace_seconds)
        left = list(self._tasks)
        for task in list(self._tasks.values()):
            task.cancel()
        if left:
            await asyncio.sleep(0)
        return left
