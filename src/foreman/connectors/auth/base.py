from __future__ import annotations

from typing import Protocol

__all__ = ["AuthStrategy"]


class AuthStrategy(Protocol):
    async def headers(self) -> dict[str, str]: ...

    def invalidate(self) -> None:
        """The server refused the current credential. Do not offer it again."""
        ...
