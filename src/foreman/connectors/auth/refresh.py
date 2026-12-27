from __future__ import annotations

import asyncio

import httpx
from pydantic import SecretStr

from foreman.utils.clock import Clock, SystemClock
from foreman.utils.retry import classify_http_error

__all__ = ["RefreshingAuth"]


class RefreshingAuth:
    """A user's delegated token, refreshed once however many calls need it.

    Most providers revoke a refresh token when it is used. If twenty calls found an
    expired token and all refreshed, nineteen would fail and the session would be
    lost. One refreshes; the others wait, look again, and find a fresh token.
    """

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        refresh_path: str,
        refresh_token: SecretStr,
        clock: Clock | None = None,
    ) -> None:
        self._http = http
        self._path = refresh_path
        self._refresh_token = refresh_token
        self._clock = clock or SystemClock()
        self._lock = asyncio.Lock()
        self._access: str | None = None
        self._expires_at = 0.0
        self.refreshes = 0

    def _fresh(self) -> bool:
        return self._access is not None and self._clock.monotonic() < self._expires_at

    async def headers(self) -> dict[str, str]:
        if not self._fresh():
            async with self._lock:
                # Without this second look, every waiter would refresh in turn.
                if not self._fresh():
                    await self._refresh()
        return {"Authorization": f"Bearer {self._access}"}

    async def _refresh(self) -> None:
        self.refreshes += 1
        response = await self._http.post(
            self._path,
            data={
                "grant_type": "refresh_token",
                "refresh_token": self._refresh_token.get_secret_value(),
            },
        )
        if response.status_code != 200:
            raise classify_http_error(response.status_code, detail="refresh refused")
        body = response.json()
        self._access = str(body["access_token"])
        self._refresh_token = SecretStr(str(body["refresh_token"]))
        self._expires_at = self._clock.monotonic() + float(body["expires_in"]) - 5

    def invalidate(self) -> None:
        self._access = None
