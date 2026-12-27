"""HMAC signatures for webhooks and service-account assertions.

An unsigned webhook is an unauthenticated write endpoint, so the signature is
checked before the body is parsed, and an old one is refused even when it is valid.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
from datetime import datetime

from foreman.core.errors import PermanentError
from foreman.core.jsonsafe import canonical_dumps, loads

__all__ = ["assertion", "sign_webhook", "verify_assertion", "verify_webhook"]


def _mac(secret: bytes, message: bytes) -> str:
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


def _same(expected: str, given: str) -> bool:
    """Constant time. Bytes, because comparing text raises on anything outside ASCII."""
    return hmac.compare_digest(expected.encode(), given.encode("utf-8", "surrogatepass"))


def sign_webhook(secret: bytes, body: bytes, at: datetime) -> str:
    """``t=<unix>,v1=<hmac>`` over the timestamp and the exact body."""
    stamp = str(int(at.timestamp()))
    return f"t={stamp},v1={_mac(secret, stamp.encode() + b'.' + body)}"


def verify_webhook(
    secret: bytes, body: bytes, header: str, now: datetime, *, tolerance_seconds: int = 300
) -> None:
    """Raise unless the signature matches and is recent."""
    parts = dict(p.split("=", 1) for p in header.split(",") if "=" in p)
    stamp, given = parts.get("t", ""), parts.get("v1", "")
    if not (stamp.isascii() and stamp.isdigit()):
        raise PermanentError("webhook signature is missing or malformed")
    if not _same(_mac(secret, stamp.encode() + b"." + body), given):
        raise PermanentError("webhook signature does not match")
    if abs(now.timestamp() - int(stamp)) > tolerance_seconds:
        raise PermanentError("webhook signature is too old")


def assertion(secret: bytes, subject: str, at: datetime) -> str:
    """A signed statement of identity, for a service account."""
    claims = canonical_dumps({"sub": subject, "iat": int(at.timestamp())}).encode()
    encoded = base64.urlsafe_b64encode(claims).decode().rstrip("=")
    return f"{encoded}.{_mac(secret, encoded.encode())}"


def verify_assertion(secret: bytes, token: str) -> str | None:
    """The subject, or ``None`` when the signature does not hold."""
    encoded, _, given = token.partition(".")
    if not _same(_mac(secret, encoded.encode("utf-8", "surrogatepass")), given):
        return None
    padded = encoded + "=" * (-len(encoded) % 4)
    subject = loads(base64.urlsafe_b64decode(padded)).get("sub")
    return str(subject) if subject else None
