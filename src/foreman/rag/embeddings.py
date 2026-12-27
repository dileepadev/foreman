"""Embeddings, each paid for once.

A vector depends on the text and on the model and on nothing else, so it is kept
under both. The same text under another model is another vector.
"""

from __future__ import annotations

import hashlib
import sqlite3
from array import array
from collections.abc import Iterable, Sequence

from foreman.providers.base import EmbeddingProvider
from foreman.utils.sqlite import Database

__all__ = ["CachedEmbedder", "text_hash"]

BATCH = 64


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class CachedEmbedder:
    def __init__(self, inner: EmbeddingProvider, db: Database | None = None) -> None:
        self._inner = inner
        self._db = db or Database()
        self._db.script(
            "CREATE TABLE IF NOT EXISTS embeddings (model_id TEXT, text_hash TEXT,"
            " vector BLOB NOT NULL, PRIMARY KEY (model_id, text_hash))"
        )
        #: Texts that had to be sent to the model. The rest were already known.
        self.computed = 0

    @property
    def model_id(self) -> str:
        return self._inner.model_id

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        hashes = [text_hash(t) for t in texts]
        known = await self._known(hashes)
        missing = {h: t for h, t in zip(hashes, texts, strict=True) if h not in known}
        todo = list(missing.items())
        for start in range(0, len(todo), BATCH):
            part = todo[start : start + BATCH]
            vectors = await self._inner.embed([t for _, t in part])
            self.computed += len(part)
            rows = [
                (self.model_id, h, array("f", v).tobytes())
                for (h, _), v in zip(part, vectors, strict=True)
            ]

            def keep(db: sqlite3.Connection, rows: list[tuple[str, str, bytes]] = rows) -> None:
                db.executemany("INSERT OR REPLACE INTO embeddings VALUES (?, ?, ?)", rows)

            await self._db.awrite(keep)
            known |= {h: list(array("f", v)) for _, h, v in rows}
        return [known[h] for h in hashes]

    async def embed_query(self, text: str) -> list[float]:
        """A question is not kept. It may name a person, and it is rarely asked twice."""
        (vector,) = await self._inner.embed([text])
        return vector

    async def _known(self, hashes: Sequence[str]) -> dict[str, list[float]]:
        found: dict[str, list[float]] = {}
        unique = sorted(set(hashes))
        for start in range(0, len(unique), 500):
            part = unique[start : start + 500]
            marks = ",".join("?" * len(part))
            rows = await self._db.aquery(
                f"SELECT text_hash, vector FROM embeddings WHERE model_id = ?"
                f" AND text_hash IN ({marks})",
                (self.model_id, *part),
            )
            found |= {h: list(array("f", v)) for h, v in rows}
        return found

    async def forget(self, hashes: Iterable[str]) -> int:
        """Drop vectors of text that was withdrawn, under every model."""
        doomed = [(h,) for h in hashes]
        return await self._db.awrite(
            lambda db: db.executemany("DELETE FROM embeddings WHERE text_hash = ?", doomed).rowcount
        )
