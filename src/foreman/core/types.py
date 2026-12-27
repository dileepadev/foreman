"""Shared type aliases used across more than one package."""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Any, NewType

from pydantic import BeforeValidator, WithJsonSchema

__all__ = ["Money", "RunId", "SpanId", "TenantId"]

RunId = NewType("RunId", str)
SpanId = NewType("SpanId", str)
TenantId = NewType("TenantId", str)


def _refuse_float(value: Any) -> Any:
    # bool is an int subclass, and True is not a price.
    if isinstance(value, float | bool):
        raise ValueError(
            f"money must be a Decimal, an int or a string, never {type(value).__name__}"
        )
    return value


#: A monetary amount in major units. A float is refused rather than converted:
#: converting would hide the place where precision was already lost. The schema asks
#: for a string, so a model is never invited to write a float in the first place.
Money = Annotated[
    Decimal,
    BeforeValidator(_refuse_float),
    WithJsonSchema(
        {
            "type": "string",
            "pattern": r"^-?\d+(\.\d+)?$",
            "description": 'A decimal number written as a string, such as "12.50".',
        }
    ),
]
