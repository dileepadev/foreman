from __future__ import annotations

from pydantic import SecretStr

from foreman.utils.clock import Clock, SystemClock
from foreman.utils.signing import assertion

__all__ = ["ServiceAccountAuth"]


class ServiceAccountAuth:
    """A named non-human identity that signs its own requests.

    The agent acts as itself here, not as the user. That is what makes "the agent
    could not have done that even if the user asked" true.
    """

    def __init__(self, account: str, secret: SecretStr, clock: Clock | None = None) -> None:
        self._account = account
        self._secret = secret
        self._clock = clock or SystemClock()

    async def headers(self) -> dict[str, str]:
        token = assertion(
            self._secret.get_secret_value().encode(), self._account, self._clock.now()
        )
        return {"Authorization": f"Assertion {token}"}

    def invalidate(self) -> None:
        """Nothing is cached. The next request signs a fresh assertion."""
