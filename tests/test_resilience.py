"""Retries, breakers, idempotency, concurrency, pagination and storage."""

from __future__ import annotations

import asyncio
import random
import sqlite3
from collections.abc import Awaitable
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from foreman.core.errors import (
    AuthExpired,
    CircuitOpen,
    ConflictError,
    ForemanError,
    PermanentError,
    RateLimited,
    ToolError,
    TransientError,
)
from foreman.utils.clock import FakeClock, SystemClock
from foreman.utils.concurrency import bounded_gather
from foreman.utils.idempotency import (
    DedupeStore,
    InMemoryDedupeStore,
    SqliteDedupeStore,
    candidate_keys,
    idempotency_key,
    normalise,
    run_once,
)
from foreman.utils.pagination import Page, paginate
from foreman.utils.ratelimit import AdaptiveLimiter, TokenBucket
from foreman.utils.retry import (
    BreakerState,
    CircuitBreaker,
    RetryPolicy,
    backoff_delay,
    classify_http_error,
    parse_retry_after,
    retry_async,
)
from foreman.utils.signing import assertion, sign_webhook, verify_assertion, verify_webhook
from foreman.utils.sqlite import Database
from foreman.utils.text import mentions
from tests.support import order_line

NOW = datetime(2026, 5, 4, 9, 59, 30, tzinfo=UTC)


class Flaky:
    """Fails with each error in turn, then answers."""

    def __init__(self, *errors: Exception) -> None:
        self.errors = list(errors)
        self.calls = 0

    async def __call__(self) -> str:
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return "ok"


# --- Classification ------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (401, AuthExpired),
        (409, ConflictError),
        (412, ConflictError),
        (429, RateLimited),
        (503, TransientError),
        (400, PermanentError),
        (403, PermanentError),
        (404, PermanentError),
        (501, PermanentError),
    ],
)
def test_a_status_becomes_an_error_that_says_what_to_do(
    status: int, kind: type[ForemanError]
) -> None:
    assert type(classify_http_error(status, detail="x")) is kind


def test_retry_after_reads_seconds_and_dates() -> None:
    clock = FakeClock(datetime(2026, 5, 4, 9, 0, tzinfo=UTC))
    assert parse_retry_after(None) is None
    assert parse_retry_after("7") == 7.0
    assert parse_retry_after("-7") == 0.0
    assert parse_retry_after("Mon, 04 May 2026 09:00:30 GMT", clock) == 30.0
    assert parse_retry_after("Mon, 04 May 2026 09:00:30 -0000", clock) == 30.0
    assert parse_retry_after("Mon, 04 May 2026 08:00:00 GMT", clock) == 0.0
    assert parse_retry_after("soon") is None
    error = classify_http_error(429, headers={"retry-after": "3"})
    assert isinstance(error, TransientError)
    assert error.retry_after_seconds == 3.0


# --- Retry ---------------------------------------------------------------------


@given(attempt=st.integers(0, 2000), seed=st.integers())
def test_backoff_stays_inside_its_ceiling(attempt: int, seed: int) -> None:
    policy = RetryPolicy()
    delay = backoff_delay(attempt, policy, random.Random(seed))
    assert 0 <= delay <= min(policy.max_seconds, policy.base_seconds * 2.0 ** min(attempt, 32))


async def test_transient_failures_are_retried_and_reported() -> None:
    clock, seen = FakeClock(), []
    operation = Flaky(TransientError("a"), TransientError("b"))
    result = await retry_async(
        operation, clock=clock, on_retry=lambda n, delay, exc: seen.append((n, str(exc)))
    )
    assert (result, operation.calls, seen) == ("ok", 3, [(1, "a"), (2, "b")])
    assert len(clock.slept) == 2


async def test_the_server_is_believed_about_when_to_return() -> None:
    clock = FakeClock()
    await retry_async(Flaky(TransientError("x", retry_after_seconds=12.5)), clock=clock)
    assert clock.slept == [12.5]


@pytest.mark.parametrize(
    "error",
    [
        PermanentError("no"),
        ConflictError("changed"),
        CircuitOpen("open"),
        TransientError("come back tomorrow", retry_after_seconds=86_400),
    ],
)
async def test_what_a_retry_cannot_fix_is_not_retried(error: Exception) -> None:
    operation = Flaky(error)
    with pytest.raises(type(error)):
        await retry_async(operation, clock=FakeClock())
    assert operation.calls == 1


async def test_retries_run_out() -> None:
    operation = Flaky(*[TransientError(str(n)) for n in range(9)])
    with pytest.raises(TransientError, match="2"):
        await retry_async(operation, policy=RetryPolicy(max_attempts=3), clock=FakeClock())
    assert operation.calls == 3


# --- Circuit breaker -----------------------------------------------------------


async def _fail(breaker: CircuitBreaker, times: int = 1) -> None:
    for _ in range(times):
        with pytest.raises(TransientError):
            await breaker.call(Flaky(TransientError("down")))


async def test_a_busy_system_is_not_a_broken_one() -> None:
    """Found under load: five refusals opened the breaker and failed forty runs."""
    busy = classify_http_error(429, headers={"retry-after": "1"})
    assert isinstance(busy, RateLimited)
    patient = CircuitBreaker("portal", failure_threshold=2, clock=FakeClock())
    for _ in range(10):
        with pytest.raises(RateLimited):
            await patient.call(Flaky(busy))
    assert patient.state is BreakerState.CLOSED
    # With another vendor to go to, being busy is reason enough to go there.
    choosy = CircuitBreaker("model", failure_threshold=2, busy_is_down=True, clock=FakeClock())
    for _ in range(2):
        with pytest.raises(RateLimited):
            await choosy.call(Flaky(busy))
    assert choosy.state is BreakerState.OPEN


async def test_breaker_opens_probes_and_closes() -> None:
    clock, moves = FakeClock(), []
    breaker = CircuitBreaker("erp", failure_threshold=2, cooldown_seconds=30, clock=clock)
    breaker.subscribe(lambda name, state: moves.append((name, state)))
    await _fail(breaker, 2)
    untouched = Flaky()
    with pytest.raises(CircuitOpen):
        await breaker.call(untouched)
    assert untouched.calls == 0
    clock.advance(30)
    await _fail(breaker)  # The probe fails, so it opens again at once.
    assert breaker.state is BreakerState.OPEN
    clock.advance(30)
    assert await breaker.call(Flaky()) == "ok"
    assert [state for _, state in moves] == ["open", "half_open", "open", "half_open", "closed"]


async def test_an_answer_we_dislike_is_not_an_outage() -> None:
    breaker = CircuitBreaker("erp", failure_threshold=1)
    with pytest.raises(PermanentError):
        await breaker.call(Flaky(PermanentError("HTTP 404")))
    assert breaker.state is BreakerState.CLOSED


async def test_only_one_probe_at_a_time() -> None:
    clock = FakeClock()
    breaker = CircuitBreaker("erp", failure_threshold=1, cooldown_seconds=1, clock=clock)
    await _fail(breaker)
    clock.advance(1)
    gate = asyncio.Event()

    async def slow() -> str:
        await gate.wait()
        return "ok"

    probe = asyncio.create_task(breaker.call(slow))
    await asyncio.sleep(0)
    with pytest.raises(CircuitOpen, match="probe"):
        await breaker.call(Flaky())
    gate.set()
    assert await probe == "ok"


# --- Rate limits ---------------------------------------------------------------


async def test_bucket_allows_a_burst_and_then_paces() -> None:
    clock = FakeClock()
    bucket = TokenBucket(2, burst=3, clock=clock)
    assert [bucket.try_acquire() for _ in range(4)] == [0, 0, 0, 0.5]
    await bucket.acquire()
    assert clock.monotonic() == pytest.approx(0.5)
    for rate, burst in ((0, 1), (1, 0)):
        with pytest.raises(ValueError, match="rate"):
            TokenBucket(rate, burst)


def test_limiter_backs_off_and_recovers_without_overshooting() -> None:
    clock = FakeClock()
    limiter = AdaptiveLimiter(16, burst=1, clock=clock)
    # Twenty requests sent together are refused together. That is one thing to learn.
    for _ in range(20):
        limiter.on_rate_limited()
    assert limiter.rate == 8
    for _ in range(10):
        clock.advance(1)
        limiter.on_rate_limited()
    assert limiter.rate == 1
    for _ in range(100):
        limiter.on_success()
    assert limiter.rate == 16


# --- Idempotency ---------------------------------------------------------------

PAYLOAD = st.dictionaries(
    st.text(max_size=5),
    st.one_of(st.integers(), st.text(max_size=8), st.booleans(), st.none(), st.decimals(
        allow_nan=False, allow_infinity=False, places=3, min_value=-1000, max_value=1000)),
    max_size=5,
)  # fmt: skip


def _key(payload: Any, *, at: datetime = NOW, tenant: str = "demo", identity: str = "PO-1") -> str:
    return idempotency_key(
        tenant=tenant, operation="confirm", business_identity=identity, payload=payload, at=at
    )


@given(PAYLOAD)
def test_key_ignores_order_and_is_stable(payload: dict[str, Any]) -> None:
    assert _key(payload) == _key(dict(reversed(payload.items())))


@given(st.integers(1, 10_000), st.integers(0, 6))
def test_equal_amounts_share_a_key_however_they_are_written(amount: int, zeros: int) -> None:
    written = Decimal(f"{amount}.{'0' * zeros}") if zeros else Decimal(amount)
    assert _key({"q": amount}) == _key({"q": written})


@given(st.decimals(0, 1000, places=2), st.decimals(0, 1000, places=2))
def test_different_amounts_never_share_a_key(one: Decimal, two: Decimal) -> None:
    assert (_key({"p": one}) == _key({"p": two})) is (one == two)


def test_key_separates_tenant_identity_and_time() -> None:
    keys = {
        _key({"q": 1}),
        _key({"q": 1}, tenant="other"),
        _key({"q": 1}, identity="PO-2"),
        _key({"q": 1}, at=NOW + timedelta(hours=1)),
        _key({"q": "1"}),
        _key({"q": True}),
    }
    assert len(keys) == 6
    assert _key({"a|b": "c"}) != _key({"a": "b|c"})


@given(st.integers(0, 3600))
def test_a_retry_within_the_hour_always_finds_the_first_write(seconds: int) -> None:
    def keys(at: datetime) -> tuple[str, str]:
        return candidate_keys(
            tenant="demo", operation="confirm", business_identity="PO-1", payload={"q": 1}, at=at
        )

    assert keys(NOW)[0] in keys(NOW + timedelta(seconds=seconds))


class _Colour(StrEnum):
    RED = "red"


def test_normalise_covers_every_type_a_payload_may_hold() -> None:
    assert normalise(_Colour.RED) == normalise("red")
    assert normalise("cafe\u0301  x") == normalise("caf\u00e9 x")
    assert normalise({3, 1}) == normalise(frozenset([1, 3]))
    assert normalise(date(2026, 1, 2)) == "d:2026-01-02"
    paris = datetime(2026, 1, 1, 13, tzinfo=UTC).astimezone()
    assert normalise(paris) == normalise(datetime(2026, 1, 1, 13, tzinfo=UTC))
    assert normalise(order_line())["quantity"] == "n:100"
    assert normalise([Decimal("0.00")]) == ["n:0"]
    for bad in (1.5, object()):
        with pytest.raises(TypeError):
            normalise(bad)


@pytest.fixture(params=["memory", "sqlite"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> tuple[DedupeStore, FakeClock]:
    clock = FakeClock()
    if request.param == "memory":
        return InMemoryDedupeStore(clock=clock), clock
    return SqliteDedupeStore(tmp_path / "d.db", clock=clock), clock


async def test_concurrent_copies_of_a_write_run_once(store: tuple[DedupeStore, FakeClock]) -> None:
    calls = 0

    async def write() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.001)
        return {"price": Decimal("1.10")}

    results = await asyncio.gather(*[run_once(store[0], ["k"], write) for _ in range(10)])
    assert calls == 1
    assert sum(not replayed for _, replayed in results) == 1
    assert [r for r, _ in results] == [{"price": "1.10"}] * 10  # First and replayed alike.


async def test_an_earlier_key_counts_and_expires(store: tuple[DedupeStore, FakeClock]) -> None:
    dedupe, clock = store

    async def first() -> dict[str, Any]:
        return {"n": 1}

    await run_once(dedupe, ["earlier"], first)

    async def write() -> dict[str, Any]:
        return {"n": 2}

    assert await run_once(dedupe, ["now", "earlier"], write) == ({"n": 1}, True)
    clock.advance(3 * 86_400)
    assert await run_once(dedupe, ["now", "earlier"], write) == ({"n": 2}, False)


async def test_a_key_cannot_be_reused_for_another_write(
    store: tuple[DedupeStore, FakeClock],
) -> None:
    async def write() -> dict[str, Any]:
        return {"n": 1}

    await run_once(store[0], ["k"], write, fingerprint="80 at 10")
    assert (await run_once(store[0], ["k"], write, fingerprint="80 at 10"))[1]
    with pytest.raises(ToolError, match="different write"):
        await run_once(store[0], ["k"], write, fingerprint="800 at 10")


async def test_a_failed_write_is_not_remembered(store: tuple[DedupeStore, FakeClock]) -> None:
    async def broken() -> dict[str, Any]:
        raise TransientError("lost")

    async def write() -> dict[str, Any]:
        return {"n": 1}

    with pytest.raises(TransientError):
        await run_once(store[0], ["k"], broken)
    assert await run_once(store[0], ["k"], write) == ({"n": 1}, False)


async def test_a_write_is_remembered_after_a_restart(tmp_path: Path) -> None:
    await SqliteDedupeStore(tmp_path / "d.db").put("k", {"n": 1})
    assert await SqliteDedupeStore(tmp_path / "d.db").get("k") == {"n": 1}


async def test_old_keys_leave_the_disk_and_their_locks_leave_memory(tmp_path: Path) -> None:
    clock = FakeClock()
    dedupe = SqliteDedupeStore(tmp_path / "d.db", clock=clock)

    async def write() -> dict[str, Any]:
        return {"order": "PO-1"}

    for n in range(20):
        await run_once(dedupe, [f"old-{n}"], write)
    clock.advance(3 * 86_400)
    await run_once(dedupe, ["new"], write)
    with closing(sqlite3.connect(tmp_path / "d.db")) as db:
        assert db.execute("SELECT key FROM idempotency").fetchall() == [("new",)]
    assert len(dedupe._locks) == 0


# --- Concurrency ---------------------------------------------------------------


@given(limit=st.integers(1, 5), outcomes=st.lists(st.booleans(), max_size=12))
async def test_gather_keeps_order_isolates_failures_and_respects_the_limit(
    limit: int, outcomes: list[bool]
) -> None:
    running = most = 0

    async def work(index: int, succeeds: bool) -> int:
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0)
        running -= 1
        if not succeeds:
            raise ValueError(str(index))
        return index

    results = await bounded_gather(
        *[work(i, ok) for i, ok in enumerate(outcomes)], limit=limit, return_exceptions=True
    )
    assert most <= limit
    assert [r if isinstance(r, int) else int(str(r)) for r in results] == [*range(len(outcomes))]
    assert [isinstance(r, int) for r in results] == outcomes


async def test_the_first_failure_cancels_the_rest() -> None:
    finished = []

    async def slow() -> None:
        await asyncio.sleep(5)
        finished.append(1)

    async def bad() -> None:
        raise ValueError("no")

    with pytest.raises(ValueError, match="no"):
        await bounded_gather(slow(), bad(), slow(), limit=2)
    assert not finished


async def test_each_item_has_its_own_timeout() -> None:
    async def wait(seconds: float) -> str:
        await asyncio.sleep(seconds)
        return "done"

    jobs: list[Awaitable[str]] = [wait(0), wait(5)]
    first, second = await bounded_gather(*jobs, limit=2, timeout=0.02, return_exceptions=True)
    assert first == "done"
    assert isinstance(second, TimeoutError)


async def test_a_limit_must_allow_something() -> None:
    with pytest.raises(ValueError, match="limit"):
        await bounded_gather(asyncio.sleep(0), limit=0)


# --- Pagination ----------------------------------------------------------------


@given(sizes=st.lists(st.integers(0, 4), min_size=1, max_size=6))
async def test_every_item_on_every_page_arrives_once(sizes: list[int]) -> None:
    pages, start = [], 0
    for size in sizes:
        pages.append([*range(start, start + size)])
        start += size

    async def fetch(cursor: str | None) -> Page[int]:
        index = int(cursor or 0)
        more = index + 1 < len(pages)
        return Page(items=pages[index], next_cursor=str(index + 1) if more else None)

    assert [item async for item in paginate(fetch)] == [*range(start)]


async def test_a_server_that_never_finishes_is_stopped() -> None:
    async def loop(cursor: str | None) -> Page[int]:
        return Page(items=[1], next_cursor="same")

    async def forever(cursor: str | None) -> Page[int]:
        return Page(items=[1], next_cursor=str(int(cursor or 0) + 1))

    with pytest.raises(PermanentError, match="repeated"):
        [_ async for _ in paginate(loop)]
    with pytest.raises(PermanentError, match="3 pages"):
        [_ async for _ in paginate(forever, max_pages=3)]


# --- Signatures ----------------------------------------------------------------

SECRET = b"test-only"


@given(body=st.binary(max_size=64))
def test_a_signed_webhook_verifies_and_a_changed_one_does_not(body: bytes) -> None:
    header = sign_webhook(SECRET, body, NOW)
    verify_webhook(SECRET, body, header, NOW)
    for secret, changed in ((SECRET, body + b"x"), (b"other", body)):
        with pytest.raises(PermanentError, match="match"):
            verify_webhook(secret, changed, header, NOW)


@given(header=st.text(max_size=40))
def test_no_header_can_do_worse_than_be_refused(header: str) -> None:
    for value in (header, f"t={header}", f"t=1,v1={header}"):
        with pytest.raises(PermanentError):
            verify_webhook(SECRET, b"{}", value, NOW)


def test_an_old_webhook_is_refused() -> None:
    header = sign_webhook(SECRET, b"{}", NOW)
    with pytest.raises(PermanentError, match="old"):
        verify_webhook(SECRET, b"{}", header, NOW + timedelta(minutes=6))


@given(token=st.text(max_size=40))
def test_assertions_name_a_subject_or_nobody(token: str) -> None:
    good = assertion(SECRET, "svc-1", NOW)
    assert verify_assertion(SECRET, good) == "svc-1"
    assert verify_assertion(b"other", good) is None
    assert verify_assertion(SECRET, token) is None
    assert verify_assertion(SECRET, f"{token}.{token}") is None


# --- Storage, text and time ----------------------------------------------------


async def test_a_failed_transaction_leaves_no_trace(tmp_path: Path) -> None:
    db = Database(tmp_path / "sub" / "x.db")
    db.script("CREATE TABLE t (v INTEGER UNIQUE)")

    def work(connection: sqlite3.Connection) -> None:
        connection.execute("INSERT INTO t VALUES (1)")
        connection.execute("INSERT INTO t VALUES (1)")

    with pytest.raises(sqlite3.IntegrityError):
        await db.awrite(work)
    assert await db.aquery("SELECT * FROM t") == []
    assert await db.aexecute("INSERT INTO t VALUES (?)", (2,)) == 1
    db.close()


def test_identifiers_match_whole() -> None:
    assert mentions("for SUP-11.", "SUP-11")
    assert not mentions("for SUP-114", "SUP-11")
    assert not mentions("for X-SUP-11", "SUP-11")


async def test_the_real_clock_moves() -> None:
    clock = SystemClock()
    before = clock.monotonic()
    await clock.sleep(0.001)
    assert clock.monotonic() > before
    assert clock.now().tzinfo is UTC


@pytest.mark.parametrize("rate", [3, 5, 7, 10, 50])
def test_a_bucket_never_asks_for_a_wait_too_short_to_measure(rate: int) -> None:
    clock = FakeClock()
    clock.advance(10.3)
    bucket = TokenBucket(rate_per_second=rate, burst=1, clock=clock)
    for _ in range(500):
        while (wait := bucket.try_acquire()) > 0:
            before = clock.monotonic()
            clock.advance(wait)
            # Otherwise the caller waits, no time passes, and it waits again for ever.
            assert clock.monotonic() > before
    # And the rate still holds.
    assert clock.monotonic() - 10.3 == pytest.approx(499 / rate, rel=1e-6)
