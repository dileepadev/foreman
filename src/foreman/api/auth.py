"""Who is calling. Whether they may is asked elsewhere, by ``security/rbac.py``.

Three ways to answer, for three kinds of caller: an API key for a machine, an OAuth
token for a person, and a signed assertion for one of our own services.

See ``docs/security.md`` section 4.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from foreman.core.errors import PermanentError
from foreman.governance.audit import AuditLog
from foreman.models.tenancy import Principal, Scope
from foreman.security.rbac import ROLES
from foreman.security.tokens import InvalidToken, TokenValidator
from foreman.utils.clock import Clock, SystemClock
from foreman.utils.ratelimit import TokenBucket
from foreman.utils.sqlite import Database

__all__ = ["ApiKey", "ApiKeys", "Authenticator", "ServiceAccounts"]

SERVICE_PREFIX = "service:"


# --- API keys ---------------------------------------------------------------------------


class ApiKey(BaseModel):
    """What is kept about a key. The key itself is not among it."""

    model_config = ConfigDict(frozen=True)

    key_id: str
    tenant_id: str
    name: str
    role: str
    scopes: frozenset[Scope] | None = None
    #: Enough to recognise a key in a list or a log, and not enough to use one.
    shown: str
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None = None


def _digest(key: str) -> str:
    # A fast hash is right here. These are 256 random bits, so there is nothing to guess,
    # and a slow one would let a caller buy our CPU time with wrong keys.
    return hashlib.sha256(key.encode()).hexdigest()


class ApiKeys:
    """Made once, shown once, and kept only as a hash."""

    def __init__(self, db: Database, *, clock: Clock | None = None, audit: AuditLog) -> None:
        self._db = db
        self._clock = clock or SystemClock()
        self._audit = audit
        db.script(
            "CREATE TABLE IF NOT EXISTS api_keys (key_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL,"
            " hash TEXT NOT NULL UNIQUE, body TEXT NOT NULL)"
        )

    async def create(
        self,
        *,
        tenant_id: str,
        name: str,
        role: str,
        by: str,
        scopes: frozenset[Scope] | None = None,
        lifetime: timedelta = timedelta(days=90),
        kind: Literal["live", "test"] = "live",
    ) -> tuple[str, ApiKey]:
        """``(the key, its record)``. This is the only time the key can be seen."""
        if role not in ROLES:
            raise PermanentError(f"no role {role!r}")
        if lifetime <= timedelta(0):
            raise PermanentError("a key must have some time to live")
        key = f"fmn_{kind}_{secrets.token_urlsafe(32)}"
        now = self._clock.now()
        record = ApiKey(
            key_id=f"key_{secrets.token_hex(6)}",
            tenant_id=Principal(principal_id="x", tenant_id=tenant_id, role=role).tenant_id,
            name=name,
            role=role,
            scopes=scopes,
            shown=key[:13],
            created_at=now,
            expires_at=now + lifetime,
        )
        await self._db.aexecute(
            "INSERT INTO api_keys VALUES (?, ?, ?, ?)",
            (record.key_id, tenant_id, _digest(key), record.model_dump_json()),
        )
        await self._note(record, by, "created")
        return key, record

    async def verify(self, key: str) -> Principal:
        found = _digest(key)
        rows = await self._db.aquery("SELECT hash, body FROM api_keys WHERE hash = ?", (found,))
        if not rows or not hmac.compare_digest(rows[0][0], found):
            raise InvalidToken("unknown key")
        record = ApiKey.model_validate_json(rows[0][1])
        now = self._clock.now()
        if record.revoked_at and record.revoked_at <= now:
            raise InvalidToken(f"{record.key_id} was revoked")
        if record.expires_at <= now:
            raise InvalidToken(f"{record.key_id} has expired")
        return Principal(
            principal_id=record.key_id,
            tenant_id=record.tenant_id,
            role=record.role,
            kind="service",
            granted_scopes=record.scopes,
        )

    async def rotate(
        self, tenant_id: str, key_id: str, *, by: str, overlap: timedelta = timedelta(days=1)
    ) -> tuple[str, ApiKey]:
        """A new key with the same reach. The old one works until the overlap is over.

        Without an overlap, rotating a key means an outage, and so nobody would do it.
        """
        old = await self._get(tenant_id, key_id)
        key, record = await self.create(
            tenant_id=tenant_id,
            name=old.name,
            role=old.role,
            scopes=old.scopes,
            by=by,
            lifetime=old.expires_at - old.created_at,
        )
        ends = min(old.expires_at, self._clock.now() + overlap)
        await self._save(old.model_copy(update={"expires_at": ends}))
        await self._note(old, by, f"rotated into {record.key_id}")
        return key, record

    async def revoke(self, tenant_id: str, key_id: str, *, by: str) -> None:
        old = await self._get(tenant_id, key_id)
        await self._save(old.model_copy(update={"revoked_at": self._clock.now()}))
        await self._note(old, by, "revoked")

    async def all(self, tenant_id: str) -> list[ApiKey]:
        rows = await self._db.aquery("SELECT body FROM api_keys WHERE tenant_id = ?", (tenant_id,))
        keys = [ApiKey.model_validate_json(body) for (body,) in rows]
        return sorted(keys, key=lambda k: k.created_at)

    async def _get(self, tenant_id: str, key_id: str) -> ApiKey:
        for key in await self.all(tenant_id):
            if key.key_id == key_id:
                return key
        raise PermanentError(f"no key {key_id}")

    async def _save(self, record: ApiKey) -> None:
        await self._db.aexecute(
            "UPDATE api_keys SET body = ? WHERE key_id = ?",
            (record.model_dump_json(), record.key_id),
        )

    async def _note(self, record: ApiKey, by: str, decision: str) -> None:
        await self._audit.arecord(
            tenant_id=record.tenant_id,
            principal=by,
            action=f"api-key:{record.key_id}",
            decision=decision,
            reason=f"{record.name}, as {record.role}",
        )


# --- Service accounts -------------------------------------------------------------------


class ServiceAccounts:
    """Named callers of our own that sign for themselves.

    The service keeps its private key and sends a statement signed with it, good for a
    few minutes and for one use. We hold the public half, so there is nothing here that
    could be stolen and used.
    """

    MAX_LIFETIME = timedelta(minutes=5)

    def __init__(
        self, db: Database, *, audience: str, clock: Clock | None = None, audit: AuditLog
    ) -> None:
        self._db = db
        self._audience = audience
        self._clock = clock or SystemClock()
        self._audit = audit
        db.script(
            """
            CREATE TABLE IF NOT EXISTS service_accounts (
                name TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, role TEXT NOT NULL,
                public_key TEXT NOT NULL, disabled INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS used_assertions (jti TEXT PRIMARY KEY, until REAL NOT NULL);
            """
        )

    async def register(
        self, name: str, *, tenant_id: str, role: str, public_key: str, by: str
    ) -> None:
        if role not in ROLES:
            raise PermanentError(f"no role {role!r}")
        if "PUBLIC KEY" not in public_key:
            raise PermanentError("expected a public key in PEM form")
        await self._db.aexecute(
            "INSERT OR REPLACE INTO service_accounts VALUES (?, ?, ?, ?, 0)",
            (name, tenant_id, role, public_key),
        )
        await self._audit.arecord(
            tenant_id=tenant_id,
            principal=by,
            action=f"service-account:{name}",
            decision="registered",
            reason=f"as {role}",
            payload=public_key,
        )

    async def disable(self, name: str, *, by: str) -> None:
        if not await self._db.aexecute(
            "UPDATE service_accounts SET disabled = 1 WHERE name = ?", (name,)
        ):
            raise PermanentError(f"no service account {name}")
        await self._audit.arecord(
            tenant_id="*", principal=by, action=f"service-account:{name}", decision="disabled"
        )

    async def verify(self, name: str, token: str) -> Principal:
        import jwt

        rows = await self._db.aquery(
            "SELECT tenant_id, role, public_key FROM service_accounts"
            " WHERE name = ? AND disabled = 0",
            (name,),
        )
        if not rows:
            raise InvalidToken("unknown service account")
        tenant_id, role, public_key = rows[0]
        issuer = f"{SERVICE_PREFIX}{name}"
        try:
            claims: dict[str, Any] = jwt.decode(
                token,
                public_key,
                algorithms=["EdDSA", "ES256", "RS256"],
                audience=self._audience,
                issuer=issuer,
                options={"require": ["exp", "iat", "iss", "aud", "sub", "jti"]},
            )
        except (jwt.PyJWTError, ValueError, TypeError) as exc:
            raise InvalidToken(type(exc).__name__) from exc
        if claims["sub"] != issuer or not isinstance(claims["jti"], str):
            raise InvalidToken("an account may only speak for itself")
        if claims["exp"] - claims["iat"] > self.MAX_LIFETIME.total_seconds():
            raise InvalidToken("the assertion lives too long")
        if not await self._first_use(f"{name}/{claims['jti']}", float(claims["exp"])):
            raise InvalidToken("the assertion was already used")
        return Principal(principal_id=issuer, tenant_id=tenant_id, role=role, kind="service")

    async def _first_use(self, jti: str, until: float) -> bool:
        now = datetime.now(UTC).timestamp()

        def work(db: sqlite3.Connection) -> bool:
            db.execute("DELETE FROM used_assertions WHERE until < ?", (now - 60,))
            added = db.execute("INSERT OR IGNORE INTO used_assertions VALUES (?, ?)", (jti, until))
            return added.rowcount == 1

        return await self._db.awrite(work)


# --- Choosing between them ---------------------------------------------------------------


class Authenticator:
    """Takes a credential and names its holder, or raises :class:`InvalidToken`."""

    def __init__(
        self,
        *,
        keys: ApiKeys,
        accounts: ServiceAccounts,
        tokens: TokenValidator | None,
        audit: AuditLog,
        clock: Clock | None = None,
    ) -> None:
        self._keys = keys
        self._accounts = accounts
        self._tokens = tokens
        self._audit = audit
        # Each entry waits for the disk, so a flood of bad keys must not become a flood
        # of writes. The first of them are recorded, which is enough to notice it.
        self._noted = TokenBucket(rate_per_second=1, burst=30, clock=clock)

    async def authenticate(self, credential: str | None) -> Principal:
        try:
            return await self._identify(credential)
        except InvalidToken as exc:
            if credential and self._noted.try_acquire() == 0:
                await self._audit.arecord(
                    tenant_id="*",
                    principal=credential[:13] if credential.startswith("fmn_") else "unknown",
                    action="authenticate",
                    decision="denied",
                    reason=exc.reason,
                )
            raise

    async def _identify(self, credential: str | None) -> Principal:
        if not credential:
            raise InvalidToken("no credentials")
        if credential.startswith("fmn_"):
            return await self._keys.verify(credential)
        if name := _service_named_in(credential):
            return await self._accounts.verify(name, credential)
        if self._tokens is None:
            raise InvalidToken("access tokens are not configured")
        return await self._tokens.validate(credential)


def _service_named_in(token: str) -> str | None:
    """Which account a token claims to be from. Only used to look up the key to check it."""
    import jwt

    try:
        issuer = jwt.decode(token, options={"verify_signature": False}).get("iss")
    except jwt.PyJWTError:
        return None
    if isinstance(issuer, str) and issuer.startswith(SERVICE_PREFIX):
        return issuer.removeprefix(SERVICE_PREFIX)
    return None
