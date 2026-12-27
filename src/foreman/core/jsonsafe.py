"""JSON that never turns money into a float.

``json.loads`` reads ``12.10`` as a binary float, and a binary float cannot hold
12.10. Every JSON body that may carry money goes through this module instead, so
the first representation a price ever has is already exact.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any

from pydantic import BaseModel

__all__ = ["canonical_dumps", "decimalise", "dumps", "loads"]


def loads(text: str | bytes) -> Any:
    """Parse JSON, reading every fractional number as a ``Decimal``."""
    return json.loads(text, parse_float=Decimal)


def decimalise(value: Any) -> Any:
    """Convert floats inside an already-parsed structure.

    Some SDKs parse JSON themselves and hand back floats. ``repr`` of a float is
    the shortest string that round-trips, which is the number that was sent.
    """
    if isinstance(value, float):
        return Decimal(repr(value))
    if isinstance(value, dict):
        return {k: decimalise(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [decimalise(v) for v in value]
    return value


def _default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, set | frozenset):
        return sorted(value)
    raise TypeError(f"Cannot serialise {type(value).__name__}")


def dumps(value: Any) -> str:
    """Single-line JSON. ``Decimal`` becomes a string, so no precision is lost."""
    return json.dumps(value, default=_default, ensure_ascii=False, separators=(",", ":"))


def canonical_dumps(value: Any) -> str:
    """Byte-stable JSON for hashing: sorted keys, no whitespace."""
    return json.dumps(
        value, default=_default, ensure_ascii=True, sort_keys=True, separators=(",", ":")
    )
