"""Notices about reviews: signed, kept until delivered, and with nobody's details in them."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from foreman.bootstrap import Foreman, Paths, build
from foreman.core.errors import PermanentError
from foreman.models.review import ReviewItem
from foreman.notify.webhook import SIGNATURE_HEADER
from foreman.scenarios import SCENARIOS
from foreman.utils.clock import FakeClock
from foreman.utils.signing import verify_webhook
from tests.support import app_for, run_scenario

SECRET = "a-shared-secret-only-for-tests"


class Receiver:
    def __init__(self) -> None:
        self.got: list[httpx.Request] = []
        self.status = 200

    def client(self) -> httpx.AsyncClient:
        def answer(request: httpx.Request) -> httpx.Response:
            if self.status == 0:
                raise httpx.ConnectError("nobody there", request=request)
            self.got.append(request)
            return httpx.Response(self.status, headers={"location": "https://evil.example"})

        return httpx.AsyncClient(transport=httpx.MockTransport(answer))


def listening(app: Foreman) -> Receiver:
    receiver = Receiver()
    assert app.notifier
    app.notifier._client = receiver.client
    return receiver


HOOK = ("https://hooks.example/foreman", SecretStr(SECRET))


def an_app(clock: FakeClock, **options: Any) -> Foreman:
    return app_for(SCENARIOS["price-variance"], clock=clock, webhook=HOOK, **options)


async def test_a_notice_is_signed_and_says_what_there_is_to_decide() -> None:
    clock = FakeClock()
    app = an_app(clock)
    receiver = listening(app)
    ran = await run_scenario("price-variance", app=app)
    assert app.notifier
    report = await app.notifier.deliver_due()
    assert (report.delivered, report.waiting) == (1, 0)
    (request,) = receiver.got
    signature = request.headers[SIGNATURE_HEADER]
    verify_webhook(SECRET.encode(), request.content, signature, clock.now())
    with pytest.raises(PermanentError):
        verify_webhook(SECRET.encode(), request.content + b" ", signature, clock.now())

    body = json.loads(request.content)
    assert body["type"] == "review.opened"
    assert request.headers["idempotency-key"] == body["id"]
    review = body["review"]
    assert review["run_id"] == ran.handle.run_id
    assert review["rule"]["rule_id"]
    assert review["changes"][0]["field"] == "unit_price"
    assert "Contact 1002" not in request.content.decode()
    assert SECRET not in request.content.decode()
    assert (await app.notifier.deliver_due()).delivered == 0


async def test_a_receiver_that_is_down_gets_it_later() -> None:
    clock = FakeClock()
    app = an_app(clock)
    receiver = listening(app)
    receiver.status = 0
    await run_scenario("price-variance", app=app)
    assert app.notifier
    assert (await app.notifier.deliver_due()).waiting == 1
    assert (await app.notifier.deliver_due()).waiting == 0  # Not due yet.
    clock.advance(5)
    receiver.status = 503
    assert (await app.notifier.deliver_due()).waiting == 1
    clock.advance(30)
    receiver.status = 200
    assert (await app.notifier.deliver_due()).delivered == 1
    ids = {r.headers["idempotency-key"] for r in receiver.got}
    assert len(ids) == 1
    # Signed again each time, or the last would have been refused as too old.
    last = receiver.got[-1]
    signature = last.headers[SIGNATURE_HEADER]
    verify_webhook(SECRET.encode(), last.content, signature, clock.now(), tolerance_seconds=1)


async def test_it_stops_trying_and_says_so() -> None:
    clock = FakeClock()
    app = an_app(clock)
    listening(app).status = 302  # A redirect is not followed, and it is not a delivery.
    await run_scenario("price-variance", app=app)
    assert app.notifier
    reports = []
    for _ in range(10):
        reports.append(await app.notifier.deliver_due())
        clock.advance(86_400)
    assert sum(r.given_up for r in reports) == 1
    (entry,) = app.deps.audit.find(action="notify:webhook")
    assert (entry.decision, entry.reason) == ("given_up", "HTTP 302")


async def test_a_notice_outlives_the_process(tmp_path: Path) -> None:
    clock, paths = FakeClock(), Paths.under(tmp_path)
    await run_scenario("price-variance", app=an_app(clock, paths=paths))
    again = build(clock=clock, paths=paths, webhook=HOOK)
    receiver = listening(again)
    assert again.notifier
    assert (await again.notifier.deliver_due()).delivered == 1
    assert len(receiver.got) == 1


async def test_an_overdue_review_is_told_again() -> None:
    clock = FakeClock()
    app = an_app(clock)
    receiver = listening(app)
    await run_scenario("price-variance", app=app)
    clock.advance(25 * 3600)
    moved: list[ReviewItem] = await app.deps.reviews.age()
    assert len(moved) == 1
    assert app.notifier
    await app.notifier.deliver_due()
    kinds = {json.loads(r.content)["type"]: json.loads(r.content) for r in receiver.got}
    assert set(kinds) == {"review.opened", "review.overdue"}
    assert kinds["review.overdue"]["review"]["audience"] == "manager"


async def test_a_notice_is_forgotten_with_everything_else() -> None:
    clock = FakeClock()
    app = an_app(clock)
    listening(app)
    ran = await run_scenario("price-variance", app=app)
    assert app.notifier
    assert await app.notifier.mentions_entity("demo", ran.state.po_number)
    await app.forget("demo", ran.state.po_number, by="operator")
    assert not await app.notifier.mentions_entity("demo", ran.state.po_number)
