from __future__ import annotations

from pydantic import SecretStr

__all__ = ["ApiKeyAuth"]


class ApiKeyAuth:
    """A key in a header, never in a query string, where it would reach access logs.

    ``fallback`` is the other key of a rotation window. When the first is refused,
    the second takes over, so a rotation needs no coordinated restart.
    """

    def __init__(self, key: SecretStr, fallback: SecretStr | None = None) -> None:
        self._keys = [key, *([fallback] if fallback else [])]

    async def headers(self) -> dict[str, str]:
        return {"X-Api-Key": self._keys[0].get_secret_value()}

    def invalidate(self) -> None:
        if len(self._keys) > 1:
            self._keys.pop(0)
