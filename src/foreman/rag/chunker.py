"""Cutting a document where its meaning allows.

A clause cut in half cannot be found as a clause. So a chunk ends at a paragraph or
a table row, a heading always starts a new one, and a table that has to be split
repeats its header, because a price with no column name is noise.

See ``docs/retrieval.md`` section 3.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence

from foreman.models.knowledge import Block, Chunk, DocumentMeta
from foreman.providers.base import estimate_tokens

__all__ = ["chunk", "search_text"]

TARGET, CAP, OVERLAP = 500, 1000, 50


def _pieces(text: str, cap: int) -> Iterator[str]:
    """A paragraph over the cap, cut at sentences, and at words only when one is too long."""
    if estimate_tokens(text) <= cap:
        yield text
        return
    held = ""
    for sentence in re.split(r"(?<=[.!?;])\s+", text):
        joined = f"{held} {sentence}".strip()
        if estimate_tokens(joined) <= cap:
            held = joined
            continue
        if held:
            yield held
        held = ""
        for word in re.findall(r"\S{1,900}\s*", sentence):
            if held and estimate_tokens(held + word) > cap:
                yield held.strip()
                held = ""
            held += word
    if held.strip():
        yield held.strip()


def _tail(text: str) -> str:
    """The last sentence or two, to carry into the next chunk."""
    kept = ""
    for sentence in reversed(re.split(r"(?<=[.!?;])\s+", text)):
        joined = f"{sentence} {kept}".strip()
        if estimate_tokens(joined) > OVERLAP:
            break
        kept = joined
    return kept


def _tables(rows: Sequence[str], target: int) -> Iterator[str]:
    header, *body = rows
    held = [header]
    for row in body:
        if len(held) > 1 and estimate_tokens("\n".join([*held, row])) > target:
            yield "\n".join(held)
            held = [header]
        held.append(row)
    yield "\n".join(held)


def _sections(blocks: Sequence[Block]) -> Iterator[tuple[str, list[Block]]]:
    heading, held = "", list[Block]()
    for block in blocks:
        if block.kind == "heading":
            if held:
                yield heading, held
            heading, held = block.text, []
        else:
            held.append(block)
    if held:
        yield heading, held


def chunk(
    blocks: Sequence[Block], meta: DocumentMeta, *, target: int = TARGET, cap: int = CAP
) -> list[Chunk]:
    """Chunks in reading order, each with the whole of the document's metadata."""
    texts: list[tuple[str, str]] = []
    for heading, section in _sections(blocks):
        held = ""
        for block in section:
            if block.kind == "table":
                if held:
                    texts.append((heading, held))
                    held = ""
                texts += [(heading, part) for part in _tables(block.lines, target)]
                continue
            for piece in _pieces(block.text, cap):
                joined = f"{held}\n\n{piece}" if held else piece
                if held and estimate_tokens(joined) > target:
                    texts.append((heading, held))
                    carried = f"{_tail(held)}\n\n{piece}".strip()
                    held = carried if estimate_tokens(carried) <= cap else piece
                else:
                    held = joined
        if held:
            texts.append((heading, held))
    if not texts:  # Nothing under the headings, so the headings are the document.
        texts = [("", b.text) for b in blocks if b.text]
    return [
        Chunk(chunk_id=f"{meta.doc_id}#{i}", position=i, heading=heading, text=text, meta=meta)
        for i, (heading, text) in enumerate(texts, start=1)
    ]


def search_text(chunk: Chunk) -> str:
    """What is indexed: the chunk, and where it stands. A clause rarely repeats its title."""
    return "\n".join(t for t in (chunk.meta.title, chunk.heading, chunk.text) if t)
