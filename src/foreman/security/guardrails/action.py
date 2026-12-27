"""How often a tenant may use a tool.

The last thing between a loop that nobody noticed and a system of record. It counts
calls, so it holds whatever the calls say.

See ``docs/security.md`` section 2.
"""

from __future__ import annotations

from collections import OrderedDict

from foreman.models.tenancy import Scope
from foreman.security.guardrails.base import ActionRequest, Verdict, VerdictKind
from foreman.utils.clock import Clock, SystemClock
from foreman.utils.ratelimit import TokenBucket

__all__ = ["ToolRateGuardrail"]

#: Buckets kept. A bucket that has not been used for a while is full, so losing it is safe.
_MAX_BUCKETS = 10_000


class ToolRateGuardrail:
    name = "tool_rate"

    def __init__(
        self, per_minute: int = 1200, burst: int | None = None, clock: Clock | None = None
    ) -> None:
        self._per_minute = per_minute
        self._burst = burst if burst is not None else max(1, per_minute // 4)
        self._clock = clock or SystemClock()
        self._buckets: OrderedDict[tuple[str, str], TokenBucket] = OrderedDict()

    async def check(self, request: ActionRequest) -> Verdict:
        # Asking a person is never limited. That would be a way to silence the agent.
        if request.required_scope is Scope.WRITE_ESCALATIONS:
            return Verdict(kind=VerdictKind.ALLOW, guardrail=self.name)
        key = (request.principal.tenant_id, request.tool)
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = TokenBucket(self._per_minute / 60, self._burst, self._clock)
            self._buckets[key] = bucket
            if len(self._buckets) > _MAX_BUCKETS:
                self._buckets.popitem(last=False)
        self._buckets.move_to_end(key)
        if bucket.try_acquire() == 0:
            return Verdict(kind=VerdictKind.ALLOW, guardrail=self.name)
        return Verdict(
            kind=VerdictKind.HUMAN,
            guardrail=self.name,
            rule="TOOL_RATE",
            reason=f"{request.tool} was called more than {self._per_minute} times a minute",
        )
