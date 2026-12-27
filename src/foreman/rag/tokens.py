"""Words for keyword search, with part numbers left whole.

Split ``WDG-003-A`` into ``wdg``, ``003`` and ``a`` and it shares every token with
``WDG-003-B``. So the whole identifier is a token, and its pieces are too, which
lets ``WDG-003`` still find both.
"""

from __future__ import annotations

import re

__all__ = ["identifiers", "tokenise"]

_TOKEN = re.compile(r"[a-z0-9]+(?:[-_/.][a-z0-9]+)*")
_COMMON = (
    "a an and are as at be by do does for from has have if in is it its of on or shall "
    "that the their this to was were what which who will with"
)
_STOP = frozenset(_COMMON.split())


def _word(token: str) -> str:
    """Drop a plural. Anything cleverer starts to merge words that differ."""
    plural = len(token) > 3 and token.endswith("s") and not token.endswith(("ss", "us", "is"))
    return token[:-1] if plural and token.isalpha() else token


def tokenise(text: str) -> list[str]:
    tokens: list[str] = []
    for found in _TOKEN.findall(text.casefold()):
        parts = re.split(r"[-_/.]", found)
        if len(parts) > 1:
            tokens.append(found)
        tokens += [_word(p) for p in parts if p not in _STOP]
    return tokens


def identifiers(text: str) -> set[str]:
    """Tokens that name one exact thing: joined up, and holding a digit."""
    return {
        t
        for t in _TOKEN.findall(text.casefold())
        if re.search(r"[-_/]", t) and re.search(r"\d", t) and re.search(r"[a-z]", t)
    }
