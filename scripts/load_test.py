"""What happens under load, and under load with something broken.

    uv run python scripts/load_test.py                    every scenario, about a minute
    uv run python scripts/load_test.py --only burst       one of them
    uv run python scripts/load_test.py --soak 3600        steady load for an hour

Everything runs in this process against the mock systems and a scripted model, so it costs
nothing. The model waits before it answers, because a run is mostly waiting for one.

It exits with 1 when a target in ``docs/scalability.md`` section 9 is missed. The one that
matters most is the last: nothing is ever written twice.
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import os
import resource
import sys
import tempfile
import time
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from foreman.api.limits import Refused, RunQueue
from foreman.bootstrap import Foreman, Paths, build
from foreman.connectors.mocks.base import Fault
from foreman.models.agent_state import RunStatus
from foreman.models.tenancy import Principal
from foreman.providers.mock import MockProvider
from foreman.runtime.protocol import RunRequest
from foreman.runtime.steps import MAY_BE_WRITTEN
from foreman.scenarios import many_orders
from foreman.scenarios.model import competent_model

BUYER = Principal(principal_id="load-test", tenant_id="load", role="buyer")
#: Out of the way, so that what is measured is Foreman and not the portal's limit.
NO_LIMIT = 10_000_000
FIRST_ORDER = 50_000


class WaitingModel(MockProvider):
    """The script, after as long as a hosted model takes for a short answer."""

    def __init__(self, seconds: float) -> None:
        super().__init__(competent_model())
        self._seconds = seconds

    async def complete(self, *args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(self._seconds)
        return await super().complete(*args, **kwargs)


@dataclass
class Outcome:
    name: str
    runs: int
    seconds: float
    latencies: list[float]
    statuses: Counter[str]
    #: Lines the ERP holds more than once.
    twice: int
    #: Lines a run says it confirmed and the ERP does not hold.
    missing: int
    stall_ms: float
    notes: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)

    def p(self, share: float) -> float:
        ordered = sorted(self.latencies)
        return ordered[min(len(ordered) - 1, int(share * len(ordered)))] if ordered else 0.0

    def require(self, holds: bool, target: str) -> None:
        if not holds:
            self.failures.append(target)


def memory_mb() -> float:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (1024 * 1024 if sys.platform == "darwin" else 1024)


def open_files() -> int | None:
    folder = Path("/proc/self/fd")
    return len(os.listdir(folder)) if folder.exists() else None


@asynccontextmanager
async def watch_the_loop() -> AsyncIterator[list[float]]:
    """How late the event loop is, which is how long anything blocked it."""
    late = [0.0]

    async def tick() -> None:
        while True:
            asked = time.perf_counter()
            await asyncio.sleep(0.01)
            late[0] = max(late[0], (time.perf_counter() - asked - 0.01) * 1000)

    task = asyncio.create_task(tick())
    try:
        yield late
    finally:
        task.cancel()


def system(folder: Path, orders: int, *, model_seconds: float = 0.0, **options: Any) -> Foreman:
    options.setdefault("portal_requests_per_minute", NO_LIMIT)
    return build(
        world=many_orders(orders),
        model=WaitingModel(model_seconds),
        paths=Paths.under(folder),
        tool_calls_per_minute=NO_LIMIT,
        **options,
    )


def order(number: int) -> RunRequest:
    n = FIRST_ORDER + number
    return RunRequest(po_number=f"PO-{n}", confirmation_id=f"C-{n}", caller=BUYER)


async def check(
    name: str, app: Foreman, seconds: float, latencies: list[float], stall: float
) -> Outcome:
    """Compare what the runs say they did with what the ERP was told."""
    statuses: Counter[str] = Counter()
    twice = missing = 0
    states = {}
    for summary in await app.deps.store.runs(limit=100_000):
        state = await app.deps.store.load(summary.run_id)
        statuses[state.status.value] += 1
        states[state.po_number] = state
    for po, state in states.items():
        held = Counter(row["line"] for row in app.mocks.ledger.for_order(po))
        twice += sum(n - 1 for n in held.values())
        said = {line.line_id for line in state.line_states.values() if line.status.is_written}
        missing += len(said - set(held))
    found = Outcome(
        name, sum(statuses.values()), seconds, latencies, statuses, twice, missing, stall
    )
    found.require(twice == 0, f"{twice} lines written twice")
    found.require(missing == 0, f"{missing} lines confirmed and not written")
    found.require(RunStatus.RUNNING.value not in statuses, "a run never finished")
    return found


async def drive(app: Foreman, numbers: Sequence[int], *, at_once: int) -> tuple[float, list[float]]:
    """Run these orders, never more than ``at_once`` together. Returns the time of each."""
    waiting, took = iter(numbers), []

    async def worker() -> None:
        for number in waiting:
            began = time.perf_counter()
            await app.runtime.start(order(number))
            took.append(time.perf_counter() - began)

    began = time.perf_counter()
    async with asyncio.TaskGroup() as group:
        for _ in range(at_once):
            group.create_task(worker())
    return time.perf_counter() - began, took


# --- With nothing broken ----------------------------------------------------------------


async def sustained(folder: Path) -> Outcome:
    """Twenty at once must take no longer each than one at a time, while a model is waited for."""
    # About what a hosted model takes for a short answer. The quicker the model, the more
    # of a run is our own work, which one process does one at a time.
    model_seconds = 2.0
    alone = system(folder / "alone", 2, model_seconds=model_seconds)
    _, serial = await drive(alone, range(2), at_once=1)
    app = system(folder / "together", 60, model_seconds=model_seconds)
    async with watch_the_loop() as late:
        seconds, took = await drive(app, range(60), at_once=20)
    found = await check("sustained", app, seconds, took, late[0])
    one = sorted(serial)[-1]
    found.notes.append(
        f"p95 {found.p(0.95):.2f}s together and {one:.2f}s alone, peak {memory_mb():.0f} MB"
    )
    found.require(found.p(0.95) <= one * 1.25, "p95 at 20 at once is over 1.25 times one alone")
    found.require(memory_mb() < 500, "over 500 MB")
    return found


async def throughput(folder: Path) -> Outcome:
    """With a model that answers at once, what is left is our own work."""
    app = system(folder, 150)
    async with watch_the_loop() as late:
        seconds, took = await drive(app, range(150), at_once=20)
    found = await check("throughput", app, seconds, took, late[0])
    rate = len(took) / seconds
    found.notes.append(f"{rate:.1f} runs a second")
    found.require(rate >= 10, f"{rate:.1f} runs a second, under 10")
    return found


async def burst(folder: Path) -> Outcome:
    """A hundred at the same moment, with room for fifty. The rest are told to come back."""
    app = system(folder, 100, model_seconds=0.1)
    queue = RunQueue(max_running=20, max_per_tenant=1000, max_queued=30)
    refused, took = 0, []

    async def arrive(number: int) -> None:
        nonlocal refused
        began = time.perf_counter()
        while True:
            try:
                queue.admit(BUYER.tenant_id)
                break
            except Refused as no:
                refused += 1
                await asyncio.sleep(min(no.retry_after or 1.0, 1.0))
        done = asyncio.Event()

        async def work() -> None:
            try:
                await app.runtime.start(order(number))
            finally:
                done.set()

        queue.submit(BUYER.tenant_id, str(number), work)
        await done.wait()
        took.append(time.perf_counter() - began)

    began = time.perf_counter()
    async with watch_the_loop() as late:
        await asyncio.gather(*(arrive(n) for n in range(100)))
        left = await queue.drain()
    found = await check("burst", app, time.perf_counter() - began, took, late[0])
    found.notes.append(f"refused {refused} times, all came back")
    found.require(refused >= 50, "nothing was refused, so the queue had no limit")
    found.require(found.runs == 100, f"{100 - found.runs} runs lost")
    found.require(not left and queue.queued == 0, "the queue did not empty")
    return found


# --- With something broken --------------------------------------------------------------


async def lost_answers(folder: Path) -> Outcome:
    """The ERP writes the line and the answer never arrives. The worst thing for duplicates."""
    app = system(folder, 40)
    lost = 0
    began, took = time.perf_counter(), []
    async with watch_the_loop() as late:
        for wave in range(10):
            # Fewer in a row than open the breaker, so that every retry gets to ask again.
            fault = Fault(kind="drop_response", path_contains="/confirm", method="POST", times=4)
            app.mocks.erp.faults[:] = [fault]
            took += (await drive(app, range(wave * 4, wave * 4 + 4), at_once=4))[1]
            lost += 4 - fault.times
        seconds = time.perf_counter() - began
        # And every order a second time, as an impatient caller would.
        await drive(app, range(40), at_once=10)
    found = await check("lost answers", app, seconds, took, late[0])
    found.notes.append(f"{lost} answers lost, every order sent twice")
    found.require(lost >= 30, "too few answers were lost to say anything")
    return found


async def lost_then_down(folder: Path) -> Outcome:
    """The answers stop coming and then the ERP does. Nobody can know what was written."""
    app = system(folder, 12)
    app.mocks.erp.faults.append(
        Fault(kind="drop_response", path_contains="/confirm", method="POST", times=10_000)
    )
    async with watch_the_loop() as late:
        seconds, took = await drive(app, range(12), at_once=6)
    found = await check("lost, then down", app, seconds, took, late[0])
    silent = told = 0
    for summary in await app.deps.store.runs(limit=1000):
        state = await app.deps.store.load(summary.run_id)
        held = {row["line"] for row in app.mocks.ledger.for_order(state.po_number)}
        for line in state.line_states.values():
            if line.line_id in held and not line.status.is_written:
                told += line.summary.startswith(MAY_BE_WRITTEN)
                silent += not line.summary.startswith(MAY_BE_WRITTEN)
    found.notes.append(f"{told} lines went to a person marked as possibly written")
    found.require(silent == 0, f"{silent} written lines were reported as not written")
    found.require(told > 0, "the fault was never met")
    return found


async def rate_limited(folder: Path) -> Outcome:
    """A supplier portal that allows ten requests a second, and is asked for more."""
    app = system(folder, 40, portal_requests_per_minute=600)
    app.mocks.portal.faults.append(Fault(kind="status", status=429, retry_after="1", times=5))
    async with watch_the_loop() as late:
        seconds, took = await drive(app, range(40), at_once=20)
    found = await check("rate limited", app, seconds, took, late[0])
    found.notes.append(f"{len(app.mocks.portal.requests)} requests in {seconds:.0f}s")
    found.require(found.statuses[RunStatus.BLOCKED.value] == 0, "a limit was taken for a failure")
    return found


async def outage(folder: Path) -> Outcome:
    """The ERP is down. The breaker opens, work goes to people, and then it comes back."""
    app = system(folder, 40)
    down = Fault(kind="status", status=503, times=10_000)
    app.mocks.erp.faults.append(down)
    async with watch_the_loop() as late:
        began = time.perf_counter()
        _, took = await drive(app, range(20), at_once=10)
        asked = len(app.mocks.erp.requests)
        opened = str(app.systems.erp.breaker.state)
        down.times = 0
        # As long as the breaker waits before it tries again.
        await asyncio.sleep(31)
        _, after = await drive(app, range(20, 40), at_once=10)
    found = await check("outage", app, time.perf_counter() - began, took + after, late[0])
    states = [await app.deps.store.load(r.run_id) for r in await app.deps.store.runs(limit=1000)]
    healthy = sum(s.status in (RunStatus.COMPLETED, RunStatus.ESCALATED) for s in states[:20])
    found.notes.append(f"breaker {opened} after {asked} requests, {healthy} of 20 right afterwards")
    found.require("open" in opened.lower(), "the breaker never opened")
    found.require(asked < 20 * 3, "a system that was down was still being asked")
    found.require(healthy == 20, "it did not recover")
    return found


async def slow_system(folder: Path) -> Outcome:
    """One call in ten to logistics takes five seconds. Nobody else should notice."""
    app = system(folder, 60)
    for _ in range(6):
        app.mocks.logistics.faults.append(
            Fault(kind="slow", path_contains="/shipments", delay_seconds=5.0)
        )
    async with watch_the_loop() as late:
        seconds, took = await drive(app, range(60), at_once=20)
    found = await check("slow system", app, seconds, took, late[0])
    found.notes.append(f"p50 {found.p(0.5):.2f}s with a p95 of {found.p(0.95):.2f}s")
    found.require(found.p(0.5) < 2.5, "the quick runs waited for the slow ones")
    return found


async def soak(folder: Path, seconds: float) -> Outcome:
    """Steady load, watching for anything that only grows."""
    app = system(folder, 2000, model_seconds=0.1)
    took: list[float] = []
    began, number, marks = time.perf_counter(), 0, []
    async with watch_the_loop() as late:
        while time.perf_counter() - began < seconds:
            _, some = await drive(app, [(number + i) % 2000 for i in range(200)], at_once=20)
            took, number = took + some, number + 200
            gc.collect()
            marks.append((memory_mb(), open_files()))
    found = await check("soak", app, time.perf_counter() - began, took, late[0])
    # The first tenth is the caches filling.
    settled, last = marks[len(marks) // 10], marks[-1]
    found.notes.append(
        f"{settled[0]:.0f} to {last[0]:.0f} MB, {settled[1]} to {last[1]} open files"
    )
    found.require(last[0] < settled[0] * 1.5, "memory kept growing")
    found.require((last[1] or 0) <= (settled[1] or 0) + 5, "files were left open")
    return found


Scenario = Callable[[Path], Awaitable[Outcome]]
#: Measured one at a time, because they are about time.
TIMED: dict[str, Scenario] = {"sustained": sustained, "throughput": throughput, "burst": burst}
#: About what is right and not how fast, so these run together.
BROKEN: dict[str, Scenario] = {
    "lost-answers": lost_answers,
    "lost-then-down": lost_then_down,
    "rate-limited": rate_limited,
    "outage": outage,
    "slow-system": slow_system,
}


def render(outcomes: Sequence[Outcome]) -> str:
    rows = [
        "| Scenario | Runs | Time | p50 | p95 | p99 | Twice | Longest stall | |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    rows += [
        f"| {o.name} | {o.runs} | {o.seconds:.1f}s | {o.p(0.5):.2f}s | {o.p(0.95):.2f}s |"
        f" {o.p(0.99):.2f}s | {o.twice} | {o.stall_ms:.0f}ms | {'; '.join(o.notes)} |"
        for o in outcomes
    ]
    failures = [f"- **{o.name}:** {why}" for o in outcomes for why in o.failures]
    return "\n".join(["# Load test", "", *rows, "", *(failures or ["Every target is met."])])


async def main(only: Sequence[str], soak_seconds: float) -> list[Outcome]:
    with tempfile.TemporaryDirectory(prefix="foreman-load-") as name:
        folder = Path(name)
        if soak_seconds:
            return [await soak(folder, soak_seconds)]
        wanted = [n for n in (*TIMED, *BROKEN) if not only or n in only]
        found = [await TIMED[n](folder / n) for n in wanted if n in TIMED]
        broken = [BROKEN[n](folder / n) for n in wanted if n in BROKEN]
        return [*found, *await asyncio.gather(*broken)]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--only", action="append", choices=[*TIMED, *BROKEN], default=[])
    parser.add_argument("--soak", type=float, default=0, metavar="SECONDS")
    parser.add_argument("--report", type=Path, help="also write the report here")
    asked = parser.parse_args()
    outcomes = asyncio.run(main(asked.only, asked.soak))
    text = render(outcomes)
    print(text)
    if asked.report:
        asked.report.parent.mkdir(parents=True, exist_ok=True)
        asked.report.write_text(text + "\n", encoding="utf-8")
    sys.exit(1 if any(o.failures for o in outcomes) else 0)
