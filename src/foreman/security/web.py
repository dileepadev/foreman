"""What every HTTP surface checks before it looks at a request.

A page on the internet can make a browser send requests to a server on the same
machine. The browser says which page it was in ``Origin``, and which name it used in
``Host``, so both are checked: the second catches a name that was pointed here.

See ``docs/mcp.md`` section 7.
"""

from __future__ import annotations

from collections.abc import Collection
from urllib.parse import urlsplit

__all__ = ["is_local_name", "is_local_peer", "origin_allowed"]

_LOCAL_NAMES = frozenset({"localhost", "127.0.0.1", "::1"})


def origin_allowed(origin: str | None, allowed: Collection[str]) -> bool:
    """No origin means it was not a browser, or it was the page itself."""
    return origin is None or origin in allowed


def is_local_peer(host: str | None) -> bool:
    return host is not None and (host == "::1" or host.startswith("127."))


def is_local_name(host_header: str | None) -> bool:
    """Whether a ``Host`` header names this machine rather than something pointed at it."""
    try:
        return urlsplit(f"//{host_header or ''}").hostname in _LOCAL_NAMES
    except ValueError:
        return False
