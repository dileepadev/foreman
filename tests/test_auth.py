"""Who is let in, as whom, and what everybody else learns from being refused."""

from __future__ import annotations

import asyncio
import base64
import json
import time
from datetime import timedelta
from typing import Any

import httpx
import pytest

pytest.importorskip("jwt")
pytest.importorskip("fastapi")

from foreman.api.auth import ApiKeys, Authenticator, ServiceAccounts
from foreman.core.errors import PermanentError
from foreman.governance.audit import AuditLog
from foreman.models.tenancy import Principal, Scope
from foreman.security.tokens import InvalidToken, Jwks, StaticKeys, TokenValidator
from foreman.utils.clock import FakeClock
from foreman.utils.sqlite import Database
from tests.identity import AUDIENCE, ISSUER, Issuer
from tests.serving import served

HOUR = timedelta(hours=1)


class Door:
    """Every way in, over one database."""

    def __init__(self) -> None:
        self.clock = FakeClock()
        self.db = Database()
        self.audit = AuditLog(clock=self.clock)
        self.issuer = Issuer()
        self.keys = ApiKeys(self.db, clock=self.clock, audit=self.audit)
        self.accounts = ServiceAccounts(
            self.db, audience="foreman", clock=self.clock, audit=self.audit
        )
        self.auth = Authenticator(
            keys=self.keys,
            accounts=self.accounts,
            tokens=self.issuer.validator(),
            audit=self.audit,
            clock=self.clock,
        )

    async def key(self, **options: Any) -> str:
        given: dict[str, Any] = {"tenant_id": "demo", "name": "ci", "role": "buyer", "by": "op"}
        return (await self.keys.create(**(given | options)))[0]

    async def why(self, credential: str | None) -> str:
        with pytest.raises(InvalidToken) as refused:
            await self.auth.authenticate(credential)
        assert str(refused.value) == "the credentials were not accepted"
        return refused.value.reason


# --- API keys ---------------------------------------------------------------------------


async def test_a_key_is_kept_only_as_a_hash() -> None:
    door = Door()
    key = await door.key()
    assert key.startswith("fmn_live_")
    assert len(key) > 50
    kept = json.dumps(door.db.query("SELECT * FROM api_keys")) + json.dumps(
        [e.model_dump(mode="json") for e in door.audit.find()]
    )
    assert key not in kept
    assert key[14:] not in kept
    caller = await door.auth.authenticate(key)
    assert (caller.tenant_id, caller.role, caller.kind) == ("demo", "buyer", "service")


async def test_a_key_ends_when_it_expires_or_is_revoked() -> None:
    door = Door()
    key = await door.key(lifetime=HOUR)
    door.clock.advance(3599)
    await door.auth.authenticate(key)
    door.clock.advance(1)
    assert "expired" in await door.why(key)

    other = await door.key()
    (_, record) = await door.keys.all("demo")
    with pytest.raises(PermanentError, match="no key"):
        await door.keys.revoke("other", record.key_id, by="op")
    await door.keys.revoke("demo", record.key_id, by="op")
    assert "revoked" in await door.why(other)


async def test_rotation_leaves_time_to_change_over() -> None:
    door = Door()
    old = await door.key(scopes=frozenset({Scope.READ_ORDERS}))
    (record,) = await door.keys.all("demo")
    new, replacement = await door.keys.rotate("demo", record.key_id, by="op", overlap=HOUR)
    assert replacement.scopes == frozenset({Scope.READ_ORDERS})
    await door.auth.authenticate(old)
    await door.auth.authenticate(new)
    door.clock.advance(3600)
    await door.why(old)
    await door.auth.authenticate(new)


async def test_a_key_made_narrower_than_its_role_stays_narrow() -> None:
    door = Door()
    key = await door.key(role="manager", scopes=frozenset({Scope.READ_ORDERS}))
    assert (await door.auth.authenticate(key)).granted_scopes == frozenset({Scope.READ_ORDERS})
    with pytest.raises(PermanentError):
        await door.key(role="root")


@pytest.mark.parametrize(
    "wrong", ["fmn_live_", "fmn_live_x", "fmn_live_" + "a" * 43, "x", "", None]
)
async def test_a_wrong_key(wrong: str | None) -> None:
    await Door().why(wrong)


# --- OAuth tokens ---------------------------------------------------------------------------


async def test_a_token_names_a_person() -> None:
    door = Door()
    caller = await door.auth.authenticate(door.issuer.token(scope="read:orders admin:all"))
    assert caller == Principal(
        principal_id="buyer-1",
        tenant_id="demo",
        role="buyer",
        granted_scopes=frozenset({Scope.READ_ORDERS}),
    )
    robot = await door.auth.authenticate(door.issuer.token(sub="app", client_id="app"))
    assert robot.kind == "service"


async def test_gate_a_token_for_another_service_is_refused() -> None:
    """It is genuine, current, and signed by the right issuer. It is just not for us."""
    door = Door()
    assert await door.why(door.issuer.token(aud="https://hr.example")) == "InvalidAudienceError"
    await door.auth.authenticate(door.issuer.token(aud=[AUDIENCE, "https://hr.example"]))


async def test_what_makes_a_token_unacceptable() -> None:
    door, now = Door(), int(time.time())
    for changes, reason in (
        ({"iss": "https://evil.example"}, "InvalidIssuerError"),
        ({"exp": now - 60}, "ExpiredSignatureError"),
        ({"iat": now + 600}, "ImmatureSignatureError"),
        ({"tenant_id": 7}, "claims"),
        ({"tenant_id": "a:b"}, "claims"),
        ({"without": ("tenant_id",)}, "claims"),
        ({"without": ("exp",)}, "MissingRequiredClaimError"),
        ({"without": ("aud",)}, "MissingRequiredClaimError"),
    ):
        assert reason in await door.why(door.issuer.token(**changes)), changes
    assert await door.why(Issuer().token()) == "InvalidSignatureError"
    assert await door.why(Issuer("k2").token()) == "unknown signing key"
    assert await door.why("a" * 9000) == "too long"


async def test_the_algorithm_is_ours_to_choose() -> None:
    """Two old tricks: no signature, and the public key used as a shared secret."""
    import hashlib
    import hmac

    door = Door()
    _, body, _ = door.issuer.token().split(".")

    def part(value: Any) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    assert (
        await door.why(f"{part({'alg': 'none', 'kid': 'k1'})}.{body}.") == "algorithm not allowed"
    )
    head = f"{part({'alg': 'HS256', 'kid': 'k1'})}.{body}"
    mac = hmac.new(door.issuer.public_pem.encode(), head.encode(), hashlib.sha256).digest()
    forged = f"{head}.{base64.urlsafe_b64encode(mac).decode().rstrip('=')}"
    assert await door.why(forged) == "algorithm not allowed"
    with pytest.raises(ValueError, match="private key"):
        TokenValidator(issuer="i", audience="a", keys=StaticKeys({}), algorithms=["HS256"])
    with pytest.raises(ValueError, match="audience"):
        TokenValidator(issuer="i", audience="", keys=StaticKeys({}))


async def test_new_signing_keys_are_found_and_made_up_ones_cost_nothing() -> None:
    clock, first, second = FakeClock(), Issuer("k1"), Issuer("k2")
    published, asked, up = [first], 0, True

    def answer(_: httpx.Request) -> httpx.Response:
        nonlocal asked
        asked += 1
        if not up:
            return httpx.Response(503)
        return httpx.Response(200, json={"keys": [i.jwks["keys"][0] for i in published]})

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    keys = Jwks("https://id.example/jwks", client=client, clock=clock)
    check = TokenValidator(issuer=ISSUER, audience=AUDIENCE, keys=keys)
    await asyncio.gather(*(check.validate(first.token()) for _ in range(10)))
    assert asked == 1
    for _ in range(5):
        with pytest.raises(InvalidToken):
            await check.validate(second.token())
    assert asked == 1
    published.append(second)
    clock.advance(61)
    await check.validate(second.token())
    assert asked == 2
    # The issuer being away does not lock everybody out.
    up = False
    clock.advance(3601)
    await check.validate(first.token())
    assert asked == 3


# --- Service accounts --------------------------------------------------------------------------


async def test_a_service_signs_for_itself_once() -> None:
    door = Door()
    pem = door.issuer.public_pem
    await door.accounts.register("nightly", tenant_id="demo", role="buyer", public_key=pem, by="op")
    signed = door.issuer.assertion()
    caller = await door.auth.authenticate(signed)
    assert (caller.principal_id, caller.kind) == ("service:nightly", "service")
    assert "already used" in await door.why(signed)

    now = int(time.time())
    assert "too long" in await door.why(door.issuer.assertion(exp=now + 3600))
    assert "speak for itself" in await door.why(door.issuer.assertion(sub="service:other"))
    assert await door.why(door.issuer.assertion(aud="elsewhere")) == "InvalidAudienceError"
    assert await door.why(Issuer().assertion()) == "InvalidSignatureError"
    assert "unknown" in await door.why(door.issuer.assertion("nobody"))

    await door.accounts.disable("nightly", by="op")
    assert "unknown" in await door.why(door.issuer.assertion())


async def test_a_private_key_is_not_accepted_for_safekeeping() -> None:
    door = Door()
    marker = " ".join(["-----BEGIN", "PRIVATE", "KEY-----"])
    with pytest.raises(PermanentError, match="public key"):
        await door.accounts.register(
            "x", tenant_id="demo", role="buyer", public_key=marker, by="op"
        )


# --- Over HTTP --------------------------------------------------------------------------------


async def test_nothing_is_served_without_credentials_except_health() -> None:
    async with served(auth_required=True) as s:
        for method, path in (
            ("GET", "/runs"),
            ("POST", "/runs"),
            ("GET", "/runs/x"),
            ("GET", "/runs/x/events"),
            ("GET", "/runs/x/trace"),
            ("POST", "/runs/x/cancel"),
            ("POST", "/runs/x/resume"),
            ("GET", "/reviews"),
            ("GET", "/reviews/stats"),
            ("GET", "/reviews/x"),
            ("POST", "/reviews/x/decision"),
        ):
            response = await s.client.request(method, path)
            assert response.status_code == 401, path
            assert response.headers["www-authenticate"] == "Bearer"
        assert (await s.client.get("/health")).status_code == 200


async def test_a_new_route_cannot_forget_to_ask_who_is_calling() -> None:
    from fastapi.routing import APIRoute

    from foreman.api import history, review, runs
    from foreman.api.context import signed_in

    for router in (runs.router, history.router, review.router):
        for route in router.routes:
            assert isinstance(route, APIRoute)
            asked = [d.call for d in route.dependant.dependencies]
            assert signed_in in asked, route.path


async def test_a_machine_can_run_but_not_approve() -> None:
    async with served(auth_required=True) as s:
        key, _ = await s.service.keys.create(tenant_id="demo", name="m", role="manager", by="op")
        s.client.headers["x-api-key"] = key
        await s.finished("1002")
        (item,) = (await s.client.get("/reviews")).json()
        url = f"/reviews/{item['review_id']}/decision"
        refused = await s.client.post(url, json={"verdict": "approve"})
        assert refused.status_code == 403
        assert (await s.client.get("/reviews")).json()[0]["status"] == "open"


async def test_a_reader_reads_and_a_stranger_sees_nothing() -> None:
    async with served(auth_required=True) as s:

        async def headers(**options: Any) -> dict[str, str]:
            given: dict[str, Any] = {"tenant_id": "demo", "name": "k", "role": "buyer", "by": "op"}
            key, _ = await s.service.keys.create(**(given | options))
            return {"authorization": f"Bearer {key}"}

        buyer, viewer = await headers(), await headers(role="viewer")
        stranger = await headers(tenant_id="other", role="manager")
        run_id = (await s.start("1002", **buyer))["run_id"]
        await s.events(run_id, **buyer)
        (item,) = (await s.client.get("/reviews", headers=buyer)).json()
        body = {"po_number": "PO-1001", "confirmation_id": "C-1001"}
        assert (await s.client.get(f"/runs/{run_id}", headers=viewer)).status_code == 200
        assert (await s.client.post("/runs", json=body, headers=viewer)).status_code == 403
        paths = (f"/runs/{run_id}", f"/runs/{run_id}/events", f"/runs/{run_id}/trace")
        for path in (*paths, f"/reviews/{item['review_id']}"):
            assert (await s.client.get(path, headers=stranger)).status_code == 404, path
        assert (await s.client.get("/runs", headers=stranger)).json()["runs"] == []
        assert (await s.client.get("/reviews", headers=stranger)).json() == []
        cancel = await s.client.post(f"/runs/{run_id}/cancel", headers=stranger)
        assert cancel.status_code == 404


async def test_an_idempotency_key_does_not_reach_across_tenants() -> None:
    async with served(auth_required=True) as s:
        made = {}
        for tenant in ("demo", "other"):
            key, _ = await s.service.keys.create(tenant_id=tenant, name="k", role="buyer", by="op")
            headers = {"x-api-key": key, "idempotency-key": "same-key-1"}
            made[tenant] = await s.start("1001", **headers)
        assert made["demo"]["run_id"] != made["other"]["run_id"]
        assert made["other"]["created"]


async def test_a_flood_of_bad_keys_is_noticed_and_does_not_fill_the_log() -> None:
    async with served(auth_required=True) as s:
        bad = "fmn_live_" + "z" * 43
        for _ in range(60):
            response = await s.client.get("/runs", headers={"x-api-key": bad})
            assert response.status_code == 401
        noted = s.app.deps.audit.find(action="authenticate")
        assert 30 <= len(noted) < 45
        assert bad not in json.dumps([e.model_dump(mode="json") for e in noted])


async def test_tokens_work_over_http_with_published_keys() -> None:
    issuer = Issuer()
    async with (
        issuer.published() as jwks,
        served(
            auth_required=True, oauth_issuer=ISSUER, oauth_audience=AUDIENCE, oauth_jwks_url=jwks
        ) as s,
    ):
        for token, status in (
            (issuer.token(), 200),
            (issuer.token(aud="https://hr.example"), 401),
            (issuer.token(scope="read:suppliers"), 403),
        ):
            headers = {"authorization": f"Bearer {token}"}
            assert (await s.client.get("/runs", headers=headers)).status_code == status
        assert issuer.fetched == 1
