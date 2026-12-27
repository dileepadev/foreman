"""The same document twice, and two documents that are nearly the same.

They need opposite treatment. An exact copy is dropped. A near copy is usually a
contract and its amendment, almost identical and different in the one clause that
matters, so both are kept and linked.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable

__all__ = ["content_hash", "signature", "similarity"]

_PERMUTATIONS = 128
_SHINGLE = 4


def content_hash(text: str) -> str:
    """The same for two files whose words are the same, whatever the spacing."""
    return hashlib.sha256(" ".join(text.split()).encode()).hexdigest()


def _shingles(text: str) -> set[str]:
    words = re.findall(r"[\w.%-]+", text.casefold())
    if len(words) <= _SHINGLE:
        return {" ".join(words)}
    return {" ".join(words[i : i + _SHINGLE]) for i in range(len(words) - _SHINGLE + 1)}


def _smallest(shingles: Iterable[int], salt: int) -> int:
    # A linear permutation over a Mersenne prime. Cheap, and good enough to estimate.
    a, b, prime = 2 * salt + 1, salt * 0x9E3779B97F4A7C15 + 1, (1 << 61) - 1
    return min((a * 0x5851F42D4C957F2D * s + b) % prime for s in shingles)


def signature(text: str) -> tuple[int, ...]:
    """MinHash: a fixed-size sketch, so comparing two documents never rereads them."""
    hashed = [
        int.from_bytes(hashlib.blake2b(s.encode(), digest_size=7).digest(), "big")
        for s in _shingles(text)
    ]
    return tuple(_smallest(hashed, salt) for salt in range(1, _PERMUTATIONS + 1))


def similarity(one: tuple[int, ...], two: tuple[int, ...]) -> float:
    """Estimated overlap of the two texts, from 0 to 1."""
    return sum(a == b for a, b in zip(one, two, strict=True)) / _PERMUTATIONS
