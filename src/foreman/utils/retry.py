"""Retries, and the classification that has to come before them.

Retrying the wrong error wastes the budget and hides a permanent fault behind a
slow one, so nothing here retries until it knows what failed.

See ``docs/integration.md`` section 7.
"""

from __future__ import annotations

import random
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC
from email.utils import parsedate_to_datetime
from enum import StrEnum
from typing import TypeVar

from pydantic import BaseModel, ConfigDict, Field

from foreman.core.errors import (
    AuthExpired,
    CircuitOpen,
    ConflictError,
    ForemanError,
    PermanentError,
    RateLimited,
    TransientError,
)
from foreman.utils.clock import Clock, SystemClock

__all__ = [
    "BreakerState",
    "CircuitBreaker",
    "RetryPolicy",
    "backoff_delay",
    "classify_http_error",
    "parse_retry_after",
    "retry_async",
]

T = TypeVar("T")


def parse_retry_after(value: str | None, clock: Clock | None = None) -> float | None:
    """``Retry-After`` as seconds. The header may hold seconds or an HTTP date."""
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except ValueError:
        return None
    if when.tzinfo is None:  # "-0000" means UTC with the source zone unknown.
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - (clock or SystemClock()).now()).total_seconds())


def classify_http_error(
    status: int,
    *,
    headers: Mapping[str, str] | None = None,
    detail: str = "",
    clock: Clock | None = None,
) -> ForemanError:
    """Turn an HTTP status into an error whose type says what to do next."""
    message = f"HTTP {status}{f': {detail}' if detail else ''}"
    match status:
        case 401:
            return AuthExpired(message)
        case 409 | 412:
            return ConflictError(message)
        case 408 | 425 | 429 | 500 | 502 | 503 | 504 | 529:
            retry_after = parse_retry_after((headers or {}).get("retry-after"), clock)
            kind = RateLimited if status == 429 else TransientError
            return kind(message, retry_after_seconds=retry_after)
        case _:
            return PermanentError(message)


class RetryPolicy(BaseModel):
    model_config = ConfigDict(frozen=True)

    max_attempts: int = Field(default=4, ge=1)
    base_seconds: float = Field(default=0.2, gt=0)
    max_seconds: float = Field(default=10.0, gt=0)
    #: A server asking for longer than this is telling us to stop, not to wait.
    max_retry_after: float = Field(default=60.0, gt=0)


def backoff_delay(attempt: int, policy: RetryPolicy, rng: random.Random) -> float:
    """Exponential backoff with full jitter, for the retry after ``attempt`` (from 0).

    Full jitter spreads clients over the whole interval. Without it, everyone who
    failed in an outage returns at the same moment and causes the next one.
    """
    ceiling = min(policy.max_seconds, policy.base_seconds * 2.0 ** min(attempt, 32))
    return rng.uniform(0, ceiling)


async def retry_async[T](
    operation: Callable[[], Awaitable[T]],
    *,
    policy: RetryPolicy | None = None,
    clock: Clock | None = None,
    rng: random.Random | None = None,
    on_retry: Callable[[int, float, TransientError], None] | None = None,
    never: type[TransientError] = CircuitOpen,
) -> T:
    """Run ``operation``, retrying transient failures only, and never those of kind ``never``."""
    policy = policy or RetryPolicy()
    clock = clock or SystemClock()
    rng = rng or random.Random()
    for attempt in range(policy.max_attempts):
        try:
            return await operation()
        except (CircuitOpen, never):
            raise
        except TransientError as exc:
            asked = exc.retry_after_seconds
            last = attempt == policy.max_attempts - 1
            if last or (asked is not None and asked > policy.max_retry_after):
                raise
            # The server knows when it will be ready. The formula only guesses.
            delay = asked if asked is not None else backoff_delay(attempt, policy, rng)
            if on_retry:
                on_retry(attempt + 1, delay, exc)
            await clock.sleep(delay)
    raise AssertionError("unreachable: the last attempt returns or raises")  # pragma: no cover


class BreakerState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreaker:
    """Stops calling a system that is down, then lets one probe decide.

    Listeners hear every state change. That is how a broken connector's tools
    leave the registry instead of being chosen and failing.
    """

    def __init__(
        self,
        name: str,
        *,
        failure_threshold: int = 5,
        cooldown_seconds: float = 30.0,
        busy_is_down: bool = False,
        clock: Clock | None = None,
    ) -> None:
        """``busy_is_down`` when there is somewhere else to go, as with a second model vendor."""
        self.name = name
        self._threshold = failure_threshold
        self._cooldown = cooldown_seconds
        self._busy_is_down = busy_is_down
        self._clock = clock or SystemClock()
        self._state = BreakerState.CLOSED
        self._failures = 0
        self._opened_at = 0.0
        self._probing = False
        self._listeners: list[Callable[[str, BreakerState], None]] = []

    @property
    def state(self) -> BreakerState:
        return self._state

    def subscribe(self, listener: Callable[[str, BreakerState], None]) -> None:
        self._listeners.append(listener)

    def _move(self, state: BreakerState) -> None:
        if state is not self._state:
            self._state = state
            for listener in self._listeners:
                listener(self.name, state)

    async def call(self, operation: Callable[[], Awaitable[T]]) -> T:
        if self._state is BreakerState.OPEN:
            remaining = self._cooldown - (self._clock.monotonic() - self._opened_at)
            if remaining > 0:
                raise CircuitOpen(f"{self.name}: circuit open", retry_after_seconds=remaining)
            self._move(BreakerState.HALF_OPEN)
        if self._state is BreakerState.HALF_OPEN:
            if self._probing:
                raise CircuitOpen(f"{self.name}: circuit half-open, probe in progress")
            self._probing = True
        try:
            result = await operation()
        except TransientError as exc:
            if isinstance(exc, RateLimited) and not self._busy_is_down:
                self._record_success()
            else:
                self._record_failure()
            raise
        except ForemanError:
            # The system answered. A 404 is not an outage.
            self._record_success()
            raise
        finally:
            self._probing = False
        self._record_success()
        return result

    def _record_failure(self) -> None:
        self._failures += 1
        if self._state is BreakerState.HALF_OPEN or self._failures >= self._threshold:
            self._opened_at = self._clock.monotonic()
            self._move(BreakerState.OPEN)

    def _record_success(self) -> None:
        self._failures = 0
        self._move(BreakerState.CLOSED)
