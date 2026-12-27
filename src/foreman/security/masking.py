"""Secret redaction by pattern, applied before anything is logged or traced.

Matching a variable called ``api_key`` is easy. The key that actually leaks is the
one inside a JSON error body, and only a pattern catches that.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

__all__ = ["contains_secret", "mask_secrets", "mask_value"]

MASK = "[secret]"

_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S
    ),
    re.compile(r"\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,}"),
    re.compile(r"\bfmn_(?:live|test)_[\w-]{16,}"),
    re.compile(r"\b(?:sk|pk|rk|gsk|xai)[-_][\w-]{16,}"),
    re.compile(r"\bAIza[\w-]{30,}"),
    re.compile(r"\bgh[pousr]_\w{30,}"),
    re.compile(r"\bgithub_pat_\w{30,}"),
    re.compile(r"\bxox[abprs]-[\w-]{10,}"),
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    re.compile(r"(?<=://)[^/\s:@]+:[^/\s@]+(?=@)"),
)
_BEARER = re.compile(r"(?i)\b(bearer|basic)\s+[\w.~+/=-]{8,}")
_ASSIGNED = re.compile(
    r"(?i)([\"']?\b(?:api[_-]?key|x-api-key|client[_-]?secret|access[_-]?token|refresh[_-]?token"
    r"|password|passwd|secret|authorization)\b[\"']?\s*[:=]\s*)([\"']?)([^\s\"',;&}]{6,})"
)


def mask_secrets(text: str) -> str:
    """Replace anything shaped like a credential."""
    for pattern in _PATTERNS:
        text = pattern.sub(MASK, text)
    text = _BEARER.sub(lambda m: f"{m[1]} {MASK}", text)
    return _ASSIGNED.sub(lambda m: f"{m[1]}{m[2]}{MASK}", text)


def contains_secret(text: str) -> bool:
    return mask_secrets(text) != text


def mask_value(value: Any) -> Any:
    """Mask every string inside a structure, keys included."""
    if isinstance(value, str):
        return mask_secrets(value)
    if isinstance(value, Mapping):
        return {mask_secrets(str(k)): mask_value(v) for k, v in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [mask_value(v) for v in value]
    return value
