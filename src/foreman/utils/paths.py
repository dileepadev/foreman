"""Keeping a file path inside the folders it is allowed in."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

__all__ = ["is_within"]


def is_within(path: Path, allowed: Sequence[Path]) -> bool:
    """Whether a path is inside one of the folders, once links and ``..`` are resolved."""
    real = path.resolve()
    return any(real == root or root in real.parents for root in (r.resolve() for r in allowed))
