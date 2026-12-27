"""Checks on what comes in, before a model reads any of it.

Only size and shape can refuse a document here. Something that looks like an attack
is flagged and read with less trust, because refusing it would tell its author what
the detector looks for, and would let a clumsy phrase stop a real delivery.

See ``docs/security.md`` section 2.
"""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict

from foreman.security.injection import InjectionFlag, scan
from foreman.security.privacy import detect_pii

__all__ = ["MAX_DOCUMENT_CHARS", "CheckedInput", "check_document", "check_identifier"]

MAX_DOCUMENT_CHARS = 60_000

_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,63}")


class CheckedInput(BaseModel):
    model_config = ConfigDict(frozen=True)

    flags: tuple[InjectionFlag, ...] = ()
    #: Why this cannot be read at all. Empty when it can.
    refused: str = ""

    @property
    def kinds(self) -> list[str]:
        return sorted({flag.kind for flag in self.flags})


def check_document(text: str, *, max_chars: int = MAX_DOCUMENT_CHARS) -> CheckedInput:
    """Size first, so an oversized document cannot also cost a scan of all of it."""
    if len(text) > max_chars:
        return CheckedInput(
            flags=tuple(scan(text[:max_chars])),
            refused=f"the document is over {max_chars} characters",
        )
    if not text.strip():
        return CheckedInput(refused="the document is empty")
    return CheckedInput(flags=tuple(scan(text)))


def check_identifier(value: str) -> str:
    """Why this is not an identifier, or an empty string when it is one.

    An order number ends up in traces, file names and prompts. An address or a
    sentence in that field is either a mistake or somebody trying something.
    """
    if not _IDENTIFIER.fullmatch(value):
        return "must be letters, digits and . _ / - only, up to 64 characters"
    if detect_pii(value):
        return "looks like personal data"
    return ""
