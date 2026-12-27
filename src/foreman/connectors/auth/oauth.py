from __future__ import annotations

import asyncio

import httpx
from pydantic import SecretStr

from foreman.core.errors import PermanentError
from foreman.utils.clock import Clock, SystemClock
from foreman.utils.retry import classify_http_error

__all__ = ["ClientCredentialsAuth"]


class ClientCredentialsAuth:
    """OAuth 2.1 client credentials: machine to machine, with short-lived tokens.

    Refreshes at 80% of the lifetime, so no request pays for the refresh and none
    is caught by an expiry in flight. Asks for the scopes it needs and no others.
    """

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        token_path: str,
        client_id: str,
        client_secret: SecretStr,
        scopes: frozenset[str],
        clock: Clock | None = None,
    ) -> None:
        self._http = http
        self._token_path = token_path
        self._client_id = client_id
        self._secret = client_secret
        self._scopes = scopes
        self._clock = clock or SystemClock()
        self._lock = asyncio.Lock()
        self._token: str | None = None
        self._refresh_at = 0.0
        self.token_requests = 0

    def _fresh(self) -> bool:
        return self._token is not None and self._clock.monotonic() < self._refresh_at

    async def headers(self) -> dict[str, str]:
        if not self._fresh():
            async with self._lock:
                if not self._fresh():
                    await self._fetch()
        return {"Authorization": f"Bearer {self._token}"}

    async def _fetch(self) -> None:
        self.token_requests += 1
        response = await self._http.post(
            self._token_path,
            data={
                "grant_type": "client_credentials",
                "client_id": self._client_id,
                "client_secret": self._secret.get_secret_value(),
                "scope": " ".join(sorted(self._scopes)),
            },
        )
        if response.status_code != 200:
            raise classify_http_error(response.status_code, detail="token request refused")
        body = response.json()
        granted = frozenset(str(body.get("scope", "")).split())
        if not self._scopes <= granted:
            raise PermanentError(f"token lacks scopes: {sorted(self._scopes - granted)}")
        self._token = str(body["access_token"])
        self._refresh_at = self._clock.monotonic() + 0.8 * float(body["expires_in"])

    def invalidate(self) -> None:
        self._token = None
