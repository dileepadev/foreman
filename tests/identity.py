"""An authorization server small enough to read: a key, and tokens signed with it."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ec import SECP256R1, generate_private_key
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from foreman.security.tokens import StaticKeys, TokenValidator
from tests.serving import listening

ISSUER = "https://id.example"
AUDIENCE = "https://foreman.example"


class Issuer:
    def __init__(self, kid: str = "k1") -> None:
        self.kid = kid
        self.private = generate_private_key(SECP256R1())
        self.fetched = 0

    @property
    def public_pem(self) -> str:
        return (
            self.private.public_key()
            .public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
            .decode()
        )

    @property
    def jwks(self) -> dict[str, Any]:
        found = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(self.private.public_key()))
        return {"keys": [{**found, "kid": self.kid, "alg": "ES256", "use": "sig"}]}

    def token(self, *, without: tuple[str, ...] = (), **changes: Any) -> str:
        now = int(time.time())
        claims = {
            "iss": ISSUER,
            "aud": AUDIENCE,
            "sub": "buyer-1",
            "tenant_id": "demo",
            "role": "buyer",
            "scope": "read:orders read:suppliers read:contracts read:logistics"
            " write:orders write:escalations",
            "iat": now,
            "exp": now + 600,
        } | changes
        kept = {k: v for k, v in claims.items() if k not in without}
        return jwt.encode(kept, self.private, algorithm="ES256", headers={"kid": self.kid})

    def assertion(self, account: str = "nightly", **changes: Any) -> str:
        now = int(time.time())
        name = f"service:{account}"
        claims = {
            "iss": name,
            "sub": name,
            "aud": "foreman",
            "iat": now,
            "exp": now + 120,
            "jti": uuid.uuid4().hex,
        } | changes
        return jwt.encode(claims, self.private, algorithm="ES256")

    def validator(self, audience: str = AUDIENCE) -> TokenValidator:
        keys = StaticKeys({self.kid: self.private.public_key()})
        return TokenValidator(issuer=ISSUER, audience=audience, keys=keys)

    @asynccontextmanager
    async def published(self) -> AsyncIterator[str]:
        """Its keys, at an address."""

        async def keys(_: Request) -> JSONResponse:
            self.fetched += 1
            return JSONResponse(self.jwks)

        async with listening(Starlette(routes=[Route("/jwks", keys)])) as url:
            yield f"{url}/jwks"
