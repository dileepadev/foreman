"""What every connector does, so that no single connector can forget it.

Projection at the edge, an idempotency key on every write, pagination hidden
behind an iterator, and a span for every call.

See ``docs/integration.md`` section 2.
"""

from __future__ import annotations

import random
from collections.abc import AsyncIterator, Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any, Protocol
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ConfigDict

from foreman.connectors.auth import AuthStrategy
from foreman.core.errors import (
    AuthExpired,
    ForemanError,
    OutcomeUnknown,
    PermanentError,
    TransientError,
)
from foreman.core.jsonsafe import dumps, loads
from foreman.obs.tracing import SpanKind, Tracer
from foreman.utils.clock import Clock, SystemClock
from foreman.utils.ratelimit import AdaptiveLimiter
from foreman.utils.retry import (
    BreakerState,
    CircuitBreaker,
    RetryPolicy,
    classify_http_error,
    retry_async,
)

__all__ = ["Connector", "HealthStatus", "HttpConnector", "MutationResult", "path"]


#: Failed before the request left, so nothing can have come of it.
_NEVER_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
#: Answers that say something broke, and not whether it broke before or after the work.
_MAY_HAVE_WORKED = frozenset({500, 502, 504})


class HealthStatus(BaseModel):
    connector: str
    healthy: bool
    breaker: BreakerState
    detail: str = ""


class MutationResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    reference: str
    replayed: bool = False


class Connector(Protocol):
    """An external system. Returns domain types, so nothing above learns its dialect."""

    @property
    def name(self) -> str: ...
    @property
    def auth(self) -> AuthStrategy: ...

    async def get(self, resource: str, /, **params: str) -> BaseModel: ...

    def list(self, resource: str, /, **params: str) -> AsyncIterator[BaseModel]: ...

    async def mutate(
        self, resource: str, payload: BaseModel, *, idempotency_key: str
    ) -> MutationResult: ...

    async def health(self) -> HealthStatus: ...


class HttpConnector:
    """Shared request path: limiter, breaker, retries, auth refresh, trace."""

    name = "http"

    def __init__(
        self,
        http: httpx.AsyncClient,
        auth: AuthStrategy,
        *,
        clock: Clock | None = None,
        tracer: Tracer | None = None,
        retry: RetryPolicy | None = None,
        breaker: CircuitBreaker | None = None,
        limiter: AdaptiveLimiter | None = None,
        rng: random.Random | None = None,
        cache_seconds: float = 60.0,
        timeout_seconds: float = 10.0,
    ) -> None:
        self._http = http
        self.auth = auth
        self._clock = clock or SystemClock()
        self._tracer = tracer or Tracer()
        self._retry = retry or RetryPolicy()
        self.breaker = breaker or CircuitBreaker(self.name, clock=self._clock)
        self._limiter = limiter
        self._rng = rng or random.Random()
        self._cache_seconds = cache_seconds
        self._timeout = timeout_seconds
        # Per connector, and a connector belongs to one tenant, so no key crosses tenants.
        self._cache: dict[str, tuple[float, Any]] = {}

    async def _send(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None,
        json: Any,
        headers: Mapping[str, str],
    ) -> httpx.Response:
        if self._limiter:
            await self._limiter.acquire()
        try:
            response = await self._http.request(
                method,
                path,
                params=params,
                # Our own encoder: the standard one would need prices to be floats.
                content=None if json is None else dumps(json).encode(),
                headers={
                    **({} if json is None else {"content-type": "application/json"}),
                    **await self.auth.headers(),
                    **headers,
                },
                timeout=self._timeout,
            )
        except httpx.TransportError as exc:
            what = "timed out" if isinstance(exc, httpx.TimeoutException) else type(exc).__name__
            raise TransientError(
                f"{self.name}: {what}", unanswered=not isinstance(exc, _NEVER_SENT)
            ) from exc
        if response.status_code >= 400:
            if response.status_code == 429 and self._limiter:
                self._limiter.on_rate_limited()
            # The body stays out of the message: it may hold a credential or personal data.
            error = classify_http_error(
                response.status_code,
                headers=response.headers,
                detail=f"{self.name} {method} {path}",
                clock=self._clock,
            )
            if isinstance(error, TransientError):
                error.unanswered = response.status_code in _MAY_HAVE_WORKED
            raise error
        if self._limiter:
            self._limiter.on_success()
        return response

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        json: Any = None,
        headers: Mapping[str, str] | None = None,
    ) -> tuple[Any, httpx.Response]:
        with self._tracer.span(
            SpanKind.CONNECTOR, f"{self.name} {method} {path}", connector=self.name, retries=0
        ) as span:
            unanswered = False

            def on_retry(attempt: int, delay: float, exc: TransientError) -> None:
                span.set(retries=attempt, last_error=str(exc), last_delay=round(delay, 3))

            async def attempt() -> httpx.Response:
                nonlocal unanswered
                try:
                    return await self.breaker.call(
                        lambda: self._send(
                            method, path, params=params, json=json, headers=headers or {}
                        )
                    )
                except TransientError as exc:
                    # Any attempt counts, not only the last: the breaker may open after it.
                    unanswered = unanswered or exc.unanswered
                    raise

            async def with_retries() -> httpx.Response:
                return await retry_async(
                    attempt,
                    policy=self._retry,
                    clock=self._clock,
                    rng=self._rng,
                    on_retry=on_retry,
                )

            async def signed_in() -> httpx.Response:
                try:
                    return await with_retries()
                except AuthExpired:
                    # Once. A second refusal means the credential is wrong, not old.
                    span.set(auth_refreshed=True)
                    self.auth.invalidate()
                    try:
                        return await with_retries()
                    except AuthExpired as exc:
                        raise PermanentError(f"{self.name}: credentials refused") from exc

            try:
                response = await signed_in()
            except ForemanError as exc:
                # Whatever came last, an earlier attempt may have been carried out.
                if unanswered and method != "GET":
                    raise OutcomeUnknown(f"{self.name}: no answer to {method} {path}") from exc
                raise
            span.set(http_status=response.status_code)
            try:
                return loads(response.content), response
            except ValueError as exc:
                if method != "GET":
                    raise OutcomeUnknown(f"{self.name}: no usable answer to {path}") from exc
                raise PermanentError(f"{self.name}: malformed response body") from exc

    async def _read(
        self, path: str, *, params: Mapping[str, str] | None = None, fresh: bool = False
    ) -> Any:
        """A cached GET. ``fresh`` skips the cache, which every read before a write must do."""
        key = f"{path}?{sorted((params or {}).items())}"
        cached = self._cache.get(key)
        if cached and not fresh and self._clock.monotonic() - cached[0] < self._cache_seconds:
            return cached[1]
        body, _ = await self._request("GET", path, params=params)
        self._cache[key] = (self._clock.monotonic(), body)
        return body

    def _forget(self) -> None:
        self._cache.clear()

    async def health(self) -> HealthStatus:
        try:
            await self._request("GET", "/health")
        except Exception as exc:
            return HealthStatus(
                connector=self.name, healthy=False, breaker=self.breaker.state, detail=str(exc)
            )
        return HealthStatus(connector=self.name, healthy=True, breaker=self.breaker.state)


def path(*segments: str) -> str:
    """A URL path from identifiers. One that would change the path is refused.

    Identifiers arrive from documents, models and other agents. ``../suppliers`` in
    place of an order number must not become a different request.
    """
    if any(not s or s.strip(".") == "" for s in segments):
        raise PermanentError("HTTP 404: not a usable identifier")
    return "/" + "/".join(quote(s, safe="") for s in segments)


def _two_places(amount: Decimal) -> Decimal:
    """At least two decimals, so one price is written one way everywhere. Never rounds."""
    exponent = amount.as_tuple().exponent
    return (
        amount.quantize(Decimal("0.01")) if isinstance(exponent, int) and exponent > -2 else amount
    )


def minor_units(value: Any) -> Decimal:
    """A price quoted in pence or cents, as major units."""
    if isinstance(value, float):
        raise TypeError("prices must be parsed as Decimal")
    return _two_places(Decimal(value) / 100)


def localised_amount(text: str, locale: str) -> Decimal:
    """``1.234,56`` in a German locale and ``1,234.56`` in a British one are the same price."""
    cleaned = text.strip().replace("\u00a0", "").replace(" ", "")
    if locale.split("_")[0] in {"de", "nl", "es", "it", "pt", "da"}:
        cleaned = cleaned.replace(".", "").replace(",", ".")
    else:
        cleaned = cleaned.replace(",", "")
    try:
        return _two_places(Decimal(cleaned))
    except ArithmeticError as exc:
        raise PermanentError(f"unreadable amount for locale {locale}") from exc


def ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise PermanentError("a timestamp without a zone cannot be ordered")
    return value
