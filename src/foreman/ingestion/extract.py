"""Files to blocks of text and tables.

A table stays a table. Flattened into prose, a price list becomes a paragraph that
holds every number and says nothing about which part each one belongs to.

See ``docs/retrieval.md`` section 2.
"""

from __future__ import annotations

import asyncio
import csv
import email
import email.policy
import io
import re
from collections.abc import Iterator, Sequence
from html.parser import HTMLParser
from typing import Literal

from foreman.core.errors import PermanentError
from foreman.models.knowledge import Block

__all__ = ["extract"]

MAX_BYTES = 20 * 1024 * 1024
MAX_PAGES = 500


def _clean(cell: object) -> str:
    return " ".join(str(cell or "").split())


def _table(rows: Sequence[Sequence[object]]) -> Block | None:
    cleaned = tuple(tuple(_clean(c) for c in row) for row in rows if any(_clean(c) for c in row))
    return Block(kind="table", rows=cleaned) if len(cleaned) > 1 else None


# --- Text ------------------------------------------------------------------------

_HEADING = re.compile(
    r"^(?:#{1,6}\s+(?P<marked>.+)|(?P<numbered>\d+(?:\.\d+)*\.?\s+[A-Z][^.|]{2,70}))$"
)
_RULE = re.compile(r"^\|?[\s:|-]+\|[\s:|-]*$")


def _cells(line: str) -> list[str]:
    return line.strip().strip("|").split("|")


def _from_text(text: str) -> Iterator[Block]:
    """Paragraphs are separated by blank lines. Rows with a ``|`` in common are a table."""
    for part in re.split(r"\n\s*\n", text.replace("\r\n", "\n")):
        lines = [line.rstrip() for line in part.split("\n") if line.strip()]
        pending: list[str] = []
        index = 0
        while index < len(lines):
            line = lines[index]
            found = _HEADING.match(line.strip())
            if "|" in line and index + 1 < len(lines) and "|" in lines[index + 1]:
                end = index
                while end < len(lines) and "|" in lines[end]:
                    end += 1
                table = _table([_cells(r) for r in lines[index:end] if not _RULE.match(r)])
                if pending:
                    yield Block(kind="text", text="\n".join(pending))
                    pending = []
                if table:
                    yield table
                index = end
                continue
            if found:
                if pending:
                    yield Block(kind="text", text="\n".join(pending))
                    pending = []
                yield Block(kind="heading", text=(found["marked"] or found["numbered"]).strip())
            else:
                pending.append(line.strip())
            index += 1
        if pending:
            yield Block(kind="text", text="\n".join(pending))


# --- Other formats -----------------------------------------------------------------


class _Html(HTMLParser):
    """Text and tables. Scripts, styles and comments are not read, visible or not."""

    _SKIP = frozenset({"script", "style", "template", "noscript", "head"})
    _BREAKS = frozenset({"p", "div", "br", "li", "h1", "h2", "h3", "h4", "tr", "section"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[Block] = []
        self._text: list[str] = []
        self._rows: list[list[str]] = []
        self._cell: list[str] | None = None
        self._skipping = 0

    def _flush(self, kind: Literal["heading", "text"] = "text") -> None:
        text = _clean("".join(self._text))
        self._text = []
        if text:
            self.blocks.append(Block(kind=kind, text=text))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SKIP:
            self._skipping += 1
        elif tag == "table":
            self._flush()
            self._rows = []
        elif tag == "tr":
            self._rows.append([])
        elif tag in ("td", "th"):
            self._cell = []
        elif tag in self._BREAKS and self._cell is None:
            self._flush()

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP:
            self._skipping = max(0, self._skipping - 1)
        elif tag in ("td", "th") and self._cell is not None:
            if self._rows:
                self._rows[-1].append(_clean("".join(self._cell)))
            self._cell = None
        elif tag == "table":
            table = _table(self._rows)
            if table:
                self.blocks.append(table)
        elif tag in ("h1", "h2", "h3", "h4"):
            self._flush("heading")
        elif tag in self._BREAKS and self._cell is None:
            self._flush()

    def handle_data(self, data: str) -> None:
        if not self._skipping:
            (self._text if self._cell is None else self._cell).append(data)

    def close(self) -> None:
        super().close()
        self._flush()


def _from_html(text: str) -> list[Block]:
    parser = _Html()
    parser.feed(text)
    parser.close()
    return parser.blocks


def _from_email(data: bytes) -> list[Block]:
    message = email.message_from_bytes(data, policy=email.policy.default)
    subject = Block(kind="heading", text=_clean(message["subject"]) or "(no subject)")
    body = message.get_body(("plain", "html"))
    if body is None:
        return [subject]
    content = str(body.get_content())
    html = body.get_content_type() == "text/html"
    return [subject, *(_from_html(content) if html else _from_text(content))]


def _from_pdf(data: bytes) -> list[Block]:
    """Tables first, then the words outside them, page by page."""
    try:
        import pdfplumber
    except ImportError:
        raise PermanentError("reading a PDF needs: uv sync --group rag") from None
    blocks: list[Block] = []
    try:
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            if len(pdf.pages) > MAX_PAGES:
                raise PermanentError(f"more than {MAX_PAGES} pages")
            for page in pdf.pages:
                found = page.find_tables()
                outside = page
                for table in found:
                    outside = outside.outside_bbox(table.bbox)
                blocks += _from_text(outside.extract_text() or "")
                blocks += [t for t in (_table(table.extract()) for table in found) if t]
                page.close()
    except PermanentError:
        raise
    except Exception as exc:
        # The parser meets hostile files. Whatever it trips over is a bad file, not a bug.
        raise PermanentError(f"not a readable PDF: {type(exc).__name__}") from exc
    return blocks


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def _extract(data: bytes, media_type: str) -> list[Block]:
    match media_type.partition(";")[0].strip().lower():
        case "application/pdf":
            return _from_pdf(data)
        case "text/html":
            return _from_html(_decode(data))
        case "text/csv":
            table = _table(list(csv.reader(io.StringIO(_decode(data)))))
            return [table] if table else []
        case "message/rfc822":
            return _from_email(data)
        case "text/plain" | "text/markdown":
            return list(_from_text(_decode(data)))
        case other:
            raise PermanentError(f"cannot read {other}")


async def extract(data: bytes, media_type: str) -> list[Block]:
    """Read a file into blocks, off the event loop. Refuses what it cannot read."""
    if len(data) > MAX_BYTES:
        raise PermanentError(f"larger than {MAX_BYTES} bytes")
    blocks = await asyncio.to_thread(_extract, data, media_type)
    if not any(b.text or b.rows for b in blocks):
        raise PermanentError("no text found. A scanned page has to be read by OCR first")
    return blocks
