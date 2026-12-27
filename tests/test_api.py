"""The service over real connections: runs, streams, reviews, limits and errors."""

from __future__ import annotations

import asyncio
import functools
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("uvicorn")

from foreman.api.limits import Refused, RequestLimiter, RunQueue
from foreman.bootstrap import Paths, build
from foreman.core.config import Settings
from foreman.models.agent_state import RunStatus
from foreman.providers.base import StepKind
from foreman.providers.mock import MockProvider
from foreman.runtime.steps import Steps
from foreman.scenarios.model import competent_model
from foreman.utils.clock import FakeClock
from tests.serving import read_events, served


def held(gate: asyncio.Event) -> MockProvider:
    """A model that waits to be let go, so that a run can be caught half-way."""
    model = MockProvider(competent_model())
    ask = model.complete

    async def complete(messages: Any, **options: Any) -> Any:
        if options["options"].step is StepKind.DECIDE:
            await gate.wait()
        return await ask(messages, **options)

    model.complete = complete  # type: ignore[method-assign]
    return model


async def until(true: Callable[[], Awaitable[bool]]) -> None:
    async with asyncio.timeout(5):
        while not await true():
            await asyncio.sleep(0.01)


# --- Runs and their events --------------------------------------------------------------


async def test_gate_a_run_streams_from_start_to_end() -> None:
    async with served() as s:
        started = await s.start("1001")
        assert (started["created"], started["status"]) == (True, "RUNNING")
        events = await s.events(started["run_id"])
        kinds = [kind for _, kind, _ in events]
        assert (kinds[0], kinds[-1]) == ("run.started", "run.finished")
        assert kinds.count("line.settled") == 3
        assert [int(i) for i, _, _ in events] == list(range(1, len(events) + 1))
        run = (await s.client.get(started["url"])).json()
        assert run["status"] == "COMPLETED"
        assert {x["status"] for x in run["lines"]} == {"CONFIRMED"}


async def test_the_first_event_arrives_before_the_work_is_done() -> None:
    gate = asyncio.Event()
    async with served(build(model=held(gate))) as s:
        body = {"po_number": "PO-1001", "confirmation_id": "C-1001"}
        accept = {"accept": "text/event-stream"}
        async with s.client.stream("POST", "/runs", json=body, headers=accept) as response:
            assert response.headers["content-type"].startswith("text/event-stream")
            stream = read_events(response)
            async with asyncio.timeout(5):
                assert (await anext(stream))[1] == "run.started"
            gate.set()
            assert [e async for e in stream][-1][1] == "run.finished"


async def test_a_stream_picks_up_where_it_broke_off_and_ends_for_good() -> None:
    async with served() as s:
        run_id = (await s.start("1002"))["run_id"]
        events = await s.events(run_id)
        half = events[len(events) // 2][0]
        rest = await s.events(run_id, **{"last-event-id": half})
        assert rest == events[len(events) // 2 + 1 :]
        done = await s.client.get(f"/runs/{run_id}/events?after={events[-1][0]}")
        assert done.status_code == 204


async def test_the_run_goes_on_when_nobody_is_watching() -> None:
    gate = asyncio.Event()
    async with served(build(model=held(gate))) as s:
        run_id = (await s.start("1001"))["run_id"]
        async with s.client.stream("GET", f"/runs/{run_id}/events") as response:
            await anext(read_events(response))
        gate.set()

        async def settled() -> bool:
            return (await s.app.runtime.state(run_id)).status is RunStatus.COMPLETED

        await until(settled)
        await until(lambda: asyncio.sleep(0, not s.service.streams))


async def test_a_quiet_stream_has_a_heartbeat(monkeypatch: pytest.MonkeyPatch) -> None:
    from foreman.api import runs

    assert runs.HEARTBEAT_SECONDS == 15
    monkeypatch.setattr(runs, "HEARTBEAT_SECONDS", 0.05)
    gate = asyncio.Event()
    async with served(build(model=held(gate))) as s:
        run_id = (await s.start("1001"))["run_id"]
        async with s.client.stream("GET", f"/runs/{run_id}/events") as response:
            async with asyncio.timeout(5):
                async for line in response.aiter_lines():
                    if line.startswith(":"):
                        break
        gate.set()


async def test_the_same_request_twice_is_one_run() -> None:
    async with served() as s:
        key = {"idempotency-key": "delivery-C-1001"}
        first = await s.start("1001", **key)
        second = await s.start("1001", **key)
        assert first["run_id"] == second["run_id"]
        assert (first["created"], second["created"]) == (True, False)
        other = {"po_number": "PO-1002", "confirmation_id": "C-1002"}
        clash = await s.client.post("/runs", json=other, headers=key)
        assert clash.status_code == 409


async def test_a_run_can_be_stopped() -> None:
    gate = asyncio.Event()
    async with served(build(model=held(gate))) as s:
        started = await s.start("1001")
        await until(lambda: asyncio.sleep(0, s.service.queue.running == 1))
        stopped = await s.client.post(f"{started['url']}/cancel")
        assert stopped.json() == {"run_id": started["run_id"], "status": "CANCELLED"}
        assert s.app.mocks.ledger.for_order("PO-1001") == []
        assert (await s.events(started["run_id"]))[-1][1] == "run.finished"


async def test_a_run_that_was_still_waiting_can_be_stopped_and_stays_stopped() -> None:
    gate, clock = asyncio.Event(), FakeClock()
    app = build(model=held(gate), clock=clock)
    async with served(app, max_concurrent_runs=1) as s:
        await s.start("1001")
        waiting = await s.start("1003")
        assert s.service.queue.queued == 1
        stopped = await s.client.post(f"{waiting['url']}/cancel")
        assert stopped.json()["status"] == "CANCELLED"
        gate.set()
        clock.advance(3600)
        await asyncio.sleep(0.2)
        assert (await s.client.get(waiting["url"])).json()["status"] == "CANCELLED"
        # Stopping what has already ended changes nothing.
        again = await s.client.post(f"{waiting['url']}/cancel")
        assert again.json()["status"] == "CANCELLED"


async def test_a_run_dropped_by_one_process_is_finished_by_the_next(tmp_path: Path) -> None:
    """Stopping the service cancels nothing. It leaves work that is still to be done."""
    clock, gate = FakeClock(), asyncio.Event()
    paths = Paths.under(tmp_path)
    from foreman.api import limits

    grace = limits.RunQueue.drain.__defaults__
    limits.RunQueue.drain.__defaults__ = (0.05,)
    try:
        async with served(build(paths=paths, clock=clock, model=held(gate))) as s:
            run_id = (await s.start("1001"))["run_id"]
            await until(lambda: asyncio.sleep(0, s.service.queue.running == 1))
    finally:
        limits.RunQueue.drain.__defaults__ = grace
    again = build(paths=paths, clock=clock)
    assert (await again.runtime.state(run_id)).status is RunStatus.RUNNING
    clock.advance(600)
    async with served(again) as s:
        await s.events(run_id)
        assert (await s.client.get(f"/runs/{run_id}")).json()["status"] == "COMPLETED"
    assert len(again.mocks.ledger.for_order("PO-1001")) == 3


async def test_a_run_that_keeps_failing_ends_up_with_a_person(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FakeClock()
    app = build(clock=clock)

    async def broken(*_: Any) -> Any:
        raise RuntimeError("a bug nobody foresaw")

    monkeypatch.setattr(Steps, "reconcile", broken)
    async with served(app) as s:
        run_id = (await s.start("1001"))["run_id"]

        async def failed(times: int) -> bool:
            return s.service.failures[run_id] == times

        for times in (1, 2):
            await until(functools.partial(failed, times))
            await asyncio.sleep(0.2)
            assert await failed(times)  # Not tried again at once.
            assert (await app.runtime.state(run_id)).status is RunStatus.RUNNING
            clock.advance(301)

        async def ended() -> bool:
            return (await app.runtime.state(run_id)).status is not RunStatus.RUNNING

        await until(ended)
        run = (await s.client.get(f"/runs/{run_id}")).json()
        assert run["stop_reason"] == "ERROR"
        assert "RuntimeError" in run["detail"]
        assert "nobody foresaw" not in run["detail"]


async def test_history_is_paged_without_gaps_or_repeats() -> None:
    async with served(max_runs_per_tenant=20) as s:
        made = [(await s.finished(n))["run_id"] for n in ("1001", "1002", "1003", "1008", "1010")]
        seen: list[str] = []
        cursor = None
        while True:
            params = {"limit": "2"} | ({"cursor": cursor} if cursor else {})
            page = (await s.client.get("/runs", params=params)).json()
            seen += [r["run_id"] for r in page["runs"]]
            cursor = page["next_cursor"]
            if cursor is None:
                break
        assert seen == made[::-1]
        waiting = (await s.client.get("/runs?status=ESCALATED")).json()["runs"]
        assert {r["po_number"] for r in waiting} == {"PO-1002", "PO-1008"}
        assert (await s.client.get("/runs?cursor=bm90IG91cnM=")).status_code == 400


async def test_a_trace_is_readable_and_has_nobody_in_it() -> None:
    async with served() as s:
        run = await s.finished("1002")
        spans = (await s.client.get(f"/runs/{run['run_id']}/trace")).json()["spans"]
        assert {"RUN", "TOOL_CALL", "RULE_EVAL"} <= {x["kind"] for x in spans}
        assert "Contact 1002" not in json.dumps(spans)


# --- Reviews ----------------------------------------------------------------------------


async def test_gate_a_review_shows_what_to_decide_and_carries_it_out() -> None:
    async with served() as s:
        run = await s.finished("1002")
        assert run["status"] == "ESCALATED"
        (item,) = (await s.client.get("/reviews")).json()
        assert item["changes"] == [
            {"field": "unit_price", "expected": "8.00", "confirmed": "8.336"}
        ]
        assert (item["ordered_value"], item["confirmed_value"]) == ("8000.00", "8336.000")
        assert item["rule"]["rule_id"] == "PRICE_TOL_003"
        assert item["source_uri"] == "portal://confirmations/C-1002"
        assert item["source_region"]
        assert item["citations"]

        url = f"/reviews/{item['review_id']}"
        decided = await s.client.post(
            f"{url}/decision", json={"verdict": "approve", "note": "agreed", "needless": True}
        )
        assert decided.json()["status"] == "COMPLETED"
        ledger = s.app.mocks.ledger.for_order("PO-1002")
        assert {(r["line"], str(r["price"])) for r in ledger} == {("L1", "8.336"), ("L2", "1.10")}
        assert (await s.client.get(url)).json()["decided_by"] == "dev"
        assert (await s.client.get("/reviews")).json() == []
        # The first decision stands.
        again = await s.client.post(f"{url}/decision", json={"verdict": "reject"})
        assert again.status_code == 409
        assert (await s.client.get("/reviews/stats")).json()["by_status"] == {"approved": 1}


async def test_a_reviewer_can_set_the_terms_and_must_set_both() -> None:
    async with served() as s:
        await s.finished("1002")
        (item,) = (await s.client.get("/reviews")).json()
        url = f"/reviews/{item['review_id']}/decision"
        half = await s.client.post(url, json={"verdict": "modify", "quantity": 900})
        assert half.status_code == 422
        stray = await s.client.post(url, json={"verdict": "approve", "quantity": 900})
        assert stray.status_code == 422
        terms = {"verdict": "modify", "quantity": 900, "unit_price": "8.10"}
        assert (await s.client.post(url, json=terms)).status_code == 200
        rows = {r["line"]: r for r in s.app.mocks.ledger.for_order("PO-1002")}
        assert (rows["L1"]["qty"], str(rows["L1"]["price"])) == (900, "8.10")


# --- Limits -------------------------------------------------------------------------------


async def test_too_many_requests_are_told_when_to_return() -> None:
    async with served(requests_per_minute=8) as s:
        answers = [await s.client.get("/runs") for _ in range(4)]
        assert [a.status_code for a in answers] == [200, 200, 429, 429]
        assert int(answers[-1].headers["retry-after"]) >= 1
        # Something has to be able to ask whether the service is alive.
        assert (await s.client.get("/health")).status_code == 200


async def test_a_tenant_has_only_so_many_runs_at_once() -> None:
    gate = asyncio.Event()
    async with served(build(model=held(gate)), max_runs_per_tenant=2) as s:
        await s.start("1001")
        await s.start("1003")
        body = {"po_number": "PO-1010", "confirmation_id": "C-1010"}
        third = await s.client.post("/runs", json=body)
        assert (third.status_code, "retry-after" in third.headers) == (429, True)
        # Refused before anything was stored, so nothing is left half-started.
        assert len(await s.app.deps.store.runs("local")) == 2
        gate.set()
        await until(lambda: asyncio.sleep(0, s.service.queue.running == 0))
        assert (await s.client.post("/runs", json=body)).status_code == 202


async def test_a_spent_allowance_stops_new_runs_and_nothing_else() -> None:
    async with served(max_tokens_per_day=1000) as s:
        run = await s.finished("1001")
        assert run["tokens"] > 1000
        body = {"po_number": "PO-1003", "confirmation_id": "C-1003"}
        refused = await s.client.post("/runs", json=body)
        assert refused.status_code == 402
        assert (await s.client.get("/runs")).status_code == 200


async def test_the_queue_is_short_and_says_so() -> None:
    clock, gate = FakeClock(), asyncio.Event()
    queue = RunQueue(max_running=2, max_per_tenant=100, max_queued=2, clock=clock)
    for i in range(4):
        queue.admit("demo")
        queue.submit("demo", f"r{i}", gate.wait)
    await asyncio.sleep(0)
    assert (queue.running, queue.queued) == (2, 2)
    with pytest.raises(Refused) as full:
        queue.admit("other")
    assert (full.value.status, full.value.retry_after) == (503, 5)
    gate.set()
    assert await queue.drain() == []
    assert (queue.running, queue.queued) == (0, 0)


async def test_retry_after_follows_how_fast_work_is_finishing() -> None:
    clock = FakeClock()
    queue = RunQueue(max_running=1, max_per_tenant=1, max_queued=0, clock=clock)
    for i in range(10):
        queue.submit("demo", f"r{i}", lambda: clock.sleep(4))
        await queue.drain()
    gate = asyncio.Event()
    queue.submit("demo", "last", gate.wait)
    await asyncio.sleep(0)
    with pytest.raises(Refused) as full:
        queue.admit("demo")
    assert full.value.retry_after == 4
    gate.set()
    await queue.drain()


async def test_a_run_that_fails_gives_its_place_back() -> None:
    queue = RunQueue(max_running=1, max_per_tenant=1, max_queued=0)

    async def fail() -> None:
        raise RuntimeError("no")

    for i in range(3):
        queue.admit("demo")
        queue.submit("demo", f"r{i}", fail)
        await queue.drain()
    assert queue.running == 0


def test_each_caller_has_its_own_allowance() -> None:
    limiter = RequestLimiter(4, FakeClock())
    limiter.check("a")
    with pytest.raises(Refused):
        limiter.check("a")
    limiter.check("b")


# --- Errors and edges ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "where"),
    [
        ({}, "body.po_number"),
        ({"po_number": "PO-1", "confirmation_id": "a@b.example.com"}, "body.confirmation_id"),
        ({"po_number": "PO 1; --", "confirmation_id": "C-1"}, "body.po_number"),
        ({"po_number": "PO-1", "confirmation_id": "C-1", "role": "manager"}, "body.role"),
        ({"po_number": "PO-1", "confirmation_id": "C-1", "caller": {}}, "body.caller"),
    ],
)
async def test_a_bad_request_is_explained_without_repeating_it(body: Any, where: str) -> None:
    async with served() as s:
        response = await s.client.post("/runs", json=body)
        assert response.status_code == 422
        error = response.json()["error"]
        assert [p["at"] for p in error["problems"]] == [where] or not body
        assert "example.com" not in response.text


async def test_what_is_not_there() -> None:
    async with served() as s:
        for method, path in (
            ("GET", "/runs/run_x"),
            ("GET", "/runs/run_x/events"),
            ("GET", "/runs/run_x/trace"),
            ("POST", "/runs/run_x/cancel"),
            ("POST", "/runs/run_x/resume"),
            ("GET", "/reviews/rev_x"),
            ("GET", "/nothing"),
        ):
            response = await s.client.request(method, path)
            assert response.status_code == 404, path
            assert response.json()["error"]["message"]


async def test_a_bug_is_not_described_to_the_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    async with served() as s:

        async def fail(*_: Any, **__: Any) -> Any:
            raise RuntimeError("password=hunter2hunter2 at /srv/app.py")

        monkeypatch.setattr(s.app.deps.store, "runs", fail)
        response = await s.client.get("/runs")
        assert response.status_code == 500
        assert "hunter2" not in response.text
        assert "/srv" not in response.text


async def test_a_page_from_elsewhere_may_not_call() -> None:
    async with served() as s:
        for origin, status in (("https://evil.example", 403), ("http://localhost:8000", 200)):
            response = await s.client.get("/runs", headers={"origin": origin})
            assert response.status_code == status
        # The same trick without an Origin: a name that was pointed at this machine.
        rebound = await s.client.get("/runs", headers={"host": "evil.example"})
        assert rebound.status_code == 401


async def test_a_large_body_is_not_read() -> None:
    async with served() as s:
        response = await s.client.post("/runs", content=b"x" * (1024 * 1024 + 1))
        assert response.status_code == 413

        async def pieces() -> Any:
            for _ in range(40):
                yield b"x" * 64 * 1024

        response = await s.client.post(
            "/runs", content=pieces(), headers={"content-type": "application/json"}
        )
        assert response.status_code == 413


async def test_health_tells_alive_from_able() -> None:
    from foreman.connectors.mocks.base import Fault

    async with served() as s:
        ready = (await s.client.get("/health/ready")).json()
        assert ready["status"] == "ok"
        s.app.mocks.crm.faults.append(Fault(kind="status", status=503, times=1000))
        less = await s.client.get("/health/ready")
        assert (less.status_code, less.json()["status"]) == (200, "degraded")
        assert (await s.client.get("/health")).json()["status"] == "ok"


async def test_upkeep_ages_reviews_without_being_asked() -> None:
    clock = FakeClock()
    async with served(build(clock=clock)) as s:
        await s.finished("1002")
        clock.advance(25 * 3600)

        async def moved() -> bool:
            (item,) = (await s.client.get("/reviews")).json()
            return bool(item["audience"] == "manager")

        await until(moved)
        assert s.app.deps.audit.find(decision="sent_to_manager")


def test_unsafe_settings_do_not_start() -> None:
    for wrong in (
        {"env": "prod", "auth_required": False},
        {"oauth_issuer": "https://id.example"},
        {"webhook_url": "https://hooks.example"},
        {"env": "prod", "webhook_url": "http://hooks.example", "webhook_secret": "s" * 32},
    ):
        with pytest.raises(ValueError, match=r"auth_required|oauth_|webhook_"):
            Settings(_env_file=None, **wrong)  # type: ignore[call-arg]
    assert Settings(_env_file=None, env="prod").needs_auth  # type: ignore[call-arg]


def test_importing_the_service_touches_nothing(tmp_path: Path) -> None:
    import os
    import subprocess
    import sys

    code = "import foreman.api.main"
    environment = {**os.environ, "FOREMAN_ENV": "nonsense"}
    done = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=environment, check=False)
    assert done.returncode == 0
    assert list(tmp_path.iterdir()) == []
