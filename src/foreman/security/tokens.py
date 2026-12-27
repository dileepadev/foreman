"""OAuth 2.1 access tokens, checked by the service they were meant for.

A valid signature is not enough. A token for another service is a good token in the
wrong place, and accepting it would let that service act here. So the audience is
checked, always, and there is no way to construct a validator without one.

See ``docs/security.md`` section 4 and ``docs/mcp.md`` section 8.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from foreman.core.errors import ForemanError
from foreman.models.tenancy import Principal, Scope
from foreman.utils.clock import Clock, SystemClock

__all__ = ["InvalidToken", "Jwks", "KeySource", "StaticKeys", "TokenValidator"]

#: Signed with a private key we do not hold. A shared-secret algorithm would let anyone
#: who can read the public key sign with it.
ALGORITHMS = ("RS256", "ES256", "EdDSA")
MAX_TOKEN_CHARS = 8192


class InvalidToken(ForemanError):  # noqa: N818
    """Not acceptable here. ``reason`` is for our log; the caller learns only that it failed."""

    def __init__(self, reason: str) -> None:
        super().__init__("the credentials were not accepted")
        self.reason = reason


class KeySource(Protocol):
    async def key(self, kid: str | None) -> Any:
        """The public key with this ID. Raises :class:`InvalidToken` when there is none."""
        ...


class StaticKeys:
    def __init__(self, keys: Mapping[str | None, Any]) -> None:
        self._keys = dict(keys)

    async def key(self, kid: str | None) -> Any:
        if kid not in self._keys:
            raise InvalidToken("unknown signing key")
        return self._keys[kid]


class Jwks:
    """The issuer's published keys, fetched when first needed and when one is new to us."""

    def __init__(
        self,
        url: str,
        *,
        client: httpx.AsyncClient | None = None,
        clock: Clock | None = None,
        min_refresh_seconds: float = 60.0,
        max_age_seconds: float = 3600.0,
    ) -> None:
        self._url = url
        self._client = client or httpx.AsyncClient(timeout=5, follow_redirects=False)
        self._clock = clock or SystemClock()
        self._min_refresh = min_refresh_seconds
        self._max_age = max_age_seconds
        self._keys: dict[str | None, Any] = {}
        self._fetched: float | None = None
        self._lock = asyncio.Lock()

    async def key(self, kid: str | None) -> Any:
        if kid not in self._keys or self._older_than(self._max_age):
            async with self._lock:
                # An unknown ID may be a new key or a made-up one. Made-up ones must not
                # turn every bad request into a request to the issuer.
                if self._older_than(self._min_refresh):
                    await self._refresh()
        if kid not in self._keys:
            raise InvalidToken("unknown signing key")
        return self._keys[kid]

    def _older_than(self, seconds: float) -> bool:
        return self._fetched is None or self._clock.monotonic() - self._fetched > seconds

    async def _refresh(self) -> None:
        import jwt

        self._fetched = self._clock.monotonic()
        try:
            response = await self._client.get(self._url)
            response.raise_for_status()
            published = jwt.PyJWKSet.from_dict(response.json())
        except (httpx.HTTPError, ValueError, jwt.PyJWTError):
            return  # Keep the keys we have. The issuer being down is not a reason to stop.
        self._keys = {k.key_id: k.key for k in published.keys}

    async def aclose(self) -> None:
        await self._client.aclose()


class _Claims(BaseModel):
    model_config = ConfigDict(extra="ignore")

    sub: str
    tenant_id: str
    role: str
    scope: str = ""
    client_id: str | None = None


class TokenValidator:
    """Turns a token into a :class:`Principal`, or refuses it."""

    def __init__(
        self,
        *,
        issuer: str,
        audience: str,
        keys: KeySource,
        algorithms: Sequence[str] = ALGORITHMS,
        leeway_seconds: int = 30,
    ) -> None:
        if not issuer or not audience:
            raise ValueError("a validator needs an issuer and an audience")
        if any(a.startswith("HS") or a.lower() == "none" for a in algorithms):
            raise ValueError("only signatures that need a private key are accepted")
        self.issuer = issuer
        self.audience = audience
        self._keys = keys
        self._algorithms = list(algorithms)
        self._leeway = leeway_seconds

    async def validate(self, token: str) -> Principal:
        import jwt

        if len(token) > MAX_TOKEN_CHARS:
            raise InvalidToken("too long")
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise InvalidToken("not a token") from exc
        if header.get("alg") not in self._algorithms:
            raise InvalidToken("algorithm not allowed")
        kid = header.get("kid")
        key = await self._keys.key(str(kid) if kid is not None else None)
        try:
            body = jwt.decode(
                token,
                key,
                algorithms=self._algorithms,
                audience=self.audience,
                issuer=self.issuer,
                leeway=self._leeway,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
            claims = _Claims.model_validate(body)
            return Principal(
                principal_id=claims.sub,
                tenant_id=claims.tenant_id,
                role=claims.role,
                # A client acting for itself is its own subject. It is not a person, and
                # only a person may approve a review.
                kind="service" if claims.client_id == claims.sub else "user",
                granted_scopes=frozenset(s for s in Scope if s.value in claims.scope.split()),
            )
        except jwt.PyJWTError as exc:
            raise InvalidToken(type(exc).__name__) from exc
        except (ValidationError, TypeError) as exc:
            raise InvalidToken("claims are missing or malformed") from exc
