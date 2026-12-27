"""Token buckets: bursts pass, the sustained rate holds."""

from __future__ import annotations

from foreman.utils.clock import Clock, SystemClock

__all__ = ["AdaptiveLimiter", "TokenBucket"]

#: A refill can land a hair under one token. The wait for the rest would be too short to
#: move the clock at all, and the caller would wait for it for ever.
_ROUNDING = 1e-9


class TokenBucket:
    def __init__(self, rate_per_second: float, burst: int, clock: Clock | None = None) -> None:
        if rate_per_second <= 0 or burst < 1:
            raise ValueError("rate must be positive and burst at least 1")
        self.rate = rate_per_second
        self.burst = burst
        self._clock = clock or SystemClock()
        self._tokens = float(burst)
        self._updated = self._clock.monotonic()

    def _refill(self) -> None:
        now = self._clock.monotonic()
        self._tokens = min(self.burst, self._tokens + (now - self._updated) * self.rate)
        self._updated = now

    def try_acquire(self) -> float:
        """Take a token. Returns 0 on success, or the seconds until one is free."""
        self._refill()
        if self._tokens >= 1 - _ROUNDING:
            self._tokens = max(0.0, self._tokens - 1)
            return 0.0
        return (1 - self._tokens) / self.rate

    async def acquire(self) -> None:
        while (wait := self.try_acquire()) > 0:
            await self._clock.sleep(wait)


class AdaptiveLimiter(TokenBucket):
    """An outbound limiter that slows down when told to and recovers gradually."""

    def __init__(self, rate_per_second: float, burst: int, clock: Clock | None = None) -> None:
        super().__init__(rate_per_second, burst, clock)
        self._configured = rate_per_second
        self._cut_at = float("-inf")

    def on_rate_limited(self) -> None:
        """Halve the rate, once for each burst of refusals.

        Requests sent together are refused together. Halving for each of them would slow
        a system down to nothing for one mistake.
        """
        now = self._clock.monotonic()
        if now - self._cut_at < 1.0:
            return
        self._cut_at = now
        self._refill()
        self.rate = max(self._configured / 16, self.rate / 2)

    def on_success(self) -> None:
        if self.rate < self._configured:
            self._refill()
            self.rate = min(self._configured, self.rate * 1.1)
