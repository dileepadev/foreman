"""What kind of document this is, and when it applies.

By rule, from the title and the header lines, so the same file is always filed the
same way. What the rules cannot place is ``other``. It is still searchable, and no
decision depends on the guess.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date, datetime
from pathlib import PurePosixPath
from typing import NamedTuple
from urllib.parse import unquote, urlparse

from foreman.models.knowledge import Block, DocType

__all__ = ["Categories", "categorise", "document_id", "plain_text"]

_KINDS: tuple[tuple[DocType, re.Pattern[str]], ...] = tuple(
    (kind, re.compile(pattern, re.IGNORECASE))
    for kind, pattern in (
        # An amendment names the contract it changes, so it is looked for first.
        (DocType.AMENDMENT, r"\b(amendment|addendum|variation (to|of) contract)\b"),
        (DocType.PRICE_LIST, r"\b(price list|price schedule|tariff)\b"),
        (DocType.SPECIFICATION, r"\b(specification|data ?sheet|drawing)\b"),
        (DocType.CONTRACT, r"\b(contract|agreement|terms and conditions)\b"),
        (DocType.CORRESPONDENCE, r"\b(re:|fwd?:|dear|email|letter|memo)\b"),
    )
)
_DATE = r"(\d{4}-\d{2}-\d{2}|\d{1,2} [A-Z][a-z]+ \d{4})"
_EFFECTIVE = re.compile(rf"\b(?:effective|valid|in force|dated?)\b[^\n\d]{{0,30}}{_DATE}", re.I)
_EXPIRES = re.compile(
    rf"\b(?:expir\w+|valid until|ends?|terminates?)\b[^\n\d]{{0,30}}{_DATE}", re.I
)
_AMENDS = re.compile(
    r"\b(?:amends|amendment to|supersedes|replaces)\b[^\n]{0,40}?\b([A-Z]{2,}[\w-]*\d[\w-]*)",
    re.IGNORECASE,
)


class Categories(NamedTuple):
    title: str
    doc_type: DocType
    effective_date: date | None
    expiry_date: date | None
    #: A reference the document says it changes or replaces.
    amends: str | None


def plain_text(blocks: Sequence[Block]) -> str:
    return "\n\n".join("\n".join(b.lines) for b in blocks)


def _date(pattern: re.Pattern[str], text: str) -> date | None:
    found = pattern.search(text)
    if not found:
        return None
    for form in ("%Y-%m-%d", "%d %B %Y"):
        try:
            return datetime.strptime(found[1], form).date()
        except ValueError:
            continue
    return None


def categorise(blocks: Sequence[Block], uri: str) -> Categories:
    text = plain_text(blocks)
    title = next((b.text for b in blocks if b.text), document_id(uri)).split("\n")[0][:120]
    # The title says what a document is. The body only says what it talks about.
    kind = next((k for k, p in _KINDS if p.search(title)), None) or next(
        (k for k, p in _KINDS if p.search(text[:400])), DocType.OTHER
    )
    amends = _AMENDS.search(text[:1000])
    return Categories(
        title=title,
        doc_type=kind,
        effective_date=_date(_EFFECTIVE, text[:1000]),
        expiry_date=_date(_EXPIRES, text[:1000]),
        amends=amends[1] if amends else None,
    )


def document_id(uri: str) -> str:
    """A short name to cite, from the file name: ``contracts/CTR-1002.md`` to ``CTR-1002``."""
    stem = PurePosixPath(unquote(urlparse(uri).path or uri)).stem
    name = re.sub(r"[^\w-]+", "-", stem, flags=re.ASCII).strip("-_")[:60]
    return name if name[:1].isalpha() else f"doc-{name}"
