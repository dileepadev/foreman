"""Where chunks live, one namespace per tenant.

A tenant is a separate set of tables and a separate object in memory. It is not a
column. A forgotten filter would leak a column's worth of data, and here there is
nothing to forget: a search that names no tenant has nowhere to look.

Permission comes before scoring, always. Counts, lengths and rarities are worked out
over what the caller may see, so a document they may not see cannot move a ranking
and give itself away.

See ``docs/retrieval.md`` section 5.
"""

from __future__ import annotations

import asyncio
import math
import re
import sqlite3
import threading
from array import array
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict

from foreman.core.errors import ForemanError
from foreman.models.knowledge import Chunk, DocType, DocumentMeta
from foreman.models.tenancy import Principal
from foreman.rag.chunker import search_text
from foreman.rag.tokens import tokenise
from foreman.utils.sqlite import Database

np: Any
try:
    import numpy as np
except ImportError:  # pragma: no cover - the base install has no numpy.
    np = None

__all__ = ["Hit", "IndexStale", "LocalIndex", "Permit", "SearchIndex", "StoredDocument", "bm25"]

K1, B = 1.2, 0.75
_TENANT = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")

Vector = Sequence[float]
Hit = tuple[str, float]


class IndexStale(ForemanError):  # noqa: N818
    """The index was built with another embedding model. Its distances mean nothing now."""


@dataclass(frozen=True)
class Permit:
    """What one caller may see at one moment, and the scope they asked for."""

    roles: frozenset[str]
    on: date
    supplier_ids: frozenset[str] | None = None
    supplier_id: str | None = None
    contract_ref: str | None = None
    doc_types: frozenset[DocType] | None = None

    @classmethod
    def of(cls, principal: Principal, on: date, **scope: Any) -> Permit:
        return cls(
            roles=frozenset({principal.role}),
            on=on,
            supplier_ids=principal.supplier_ids,
            **scope,
        )

    def allows(self, meta: DocumentMeta) -> bool:
        return (
            bool(self.roles & meta.access_roles)
            # A caller limited to some suppliers does not see a document that names none.
            and (self.supplier_ids is None or meta.supplier_id in self.supplier_ids)
            and meta.in_force(self.on)
            and self.supplier_id in (None, meta.supplier_id)
            and self.contract_ref in (None, meta.contract_ref)
            and (self.doc_types is None or meta.doc_type in self.doc_types)
        )


class StoredDocument(BaseModel):
    model_config = ConfigDict(frozen=True)

    meta: DocumentMeta
    #: What the source said, before links were worked out.
    declared: DocumentMeta
    signature: tuple[int, ...]
    amends: str | None = None
    #: Part numbers and other identifiers in the body.
    names: frozenset[str] = frozenset()
    text_hashes: tuple[str, ...]


class SearchIndex(Protocol):
    async def put(
        self,
        tenant_id: str,
        document: StoredDocument,
        chunks: Sequence[Chunk],
        vectors: Sequence[Vector],
        *,
        model_id: str,
    ) -> None: ...

    async def remove(self, tenant_id: str, doc_id: str) -> int: ...

    async def documents(self, tenant_id: str) -> dict[str, StoredDocument]: ...

    async def relabel(self, tenant_id: str, meta: DocumentMeta) -> None:
        """Change a document's metadata and leave its text and vectors alone."""
        ...

    async def chunks(self, tenant_id: str, chunk_ids: Sequence[str]) -> list[Chunk]: ...

    async def dense(
        self, tenant_id: str, vector: Vector, permit: Permit, k: int, *, model_id: str
    ) -> list[Hit]: ...

    async def sparse(
        self, tenant_id: str, tokens: Sequence[str], permit: Permit, k: int
    ) -> list[Hit]: ...


def bm25(
    query: Iterable[str], counts: dict[str, dict[str, int]], lengths: dict[str, int], k: int
) -> list[Hit]:
    """Score chunks by the words they share with the query.

    ``counts`` is word to chunk to occurrences, and ``lengths`` covers every chunk the
    caller may see. Both have been filtered before they get here.
    """
    if not lengths:
        return []
    average = sum(lengths.values()) / len(lengths) or 1.0
    scores: Counter[str] = Counter()
    for word in set(query):
        found = counts.get(word, {})
        rarity = math.log(1 + (len(lengths) - len(found) + 0.5) / (len(found) + 0.5))
        for chunk_id, n in found.items():
            weight = n + K1 * (1 - B + B * lengths[chunk_id] / average)
            scores[chunk_id] += rarity * n * (K1 + 1) / weight  # type: ignore[assignment]
    return _best(scores.items(), k)


def _best(scores: Iterable[tuple[str, float]], k: int) -> list[Hit]:
    # The ID settles ties, so the same search always gives the same order.
    return sorted(((c, float(s)) for c, s in scores if s > 0), key=lambda h: (-h[1], h[0]))[:k]


@dataclass
class _Namespace:
    """One tenant's documents, in memory, with what the two searches need."""

    generation: int = -1
    model_id: str = ""
    documents: dict[str, StoredDocument] = field(default_factory=dict)
    by_document: dict[str, list[str]] = field(default_factory=dict)
    chunks: dict[str, Chunk] = field(default_factory=dict)
    vectors: dict[str, array[float]] = field(default_factory=dict)
    words: dict[str, dict[str, int]] = field(default_factory=dict)
    lengths: dict[str, int] = field(default_factory=dict)
    _matrix: tuple[dict[str, int], Any] | None = None

    def add(self, document: StoredDocument, rows: Iterable[tuple[Chunk, array[float]]]) -> None:
        doc_id = document.meta.doc_id
        self.documents[doc_id] = document
        self.by_document[doc_id] = []
        for chunk, vector in rows:
            self.by_document[doc_id].append(chunk.chunk_id)
            self.chunks[chunk.chunk_id] = chunk
            self.vectors[chunk.chunk_id] = vector
            tokens = Counter(tokenise(search_text(chunk)))
            self.lengths[chunk.chunk_id] = sum(tokens.values())
            for token, n in tokens.items():
                self.words.setdefault(token, {})[chunk.chunk_id] = n
        self._matrix = None

    def permitted(self, permit: Permit) -> list[str]:
        return [
            chunk_id
            for doc_id, document in self.documents.items()
            if permit.allows(document.meta)
            for chunk_id in self.by_document[doc_id]
        ]

    def dense(self, vector: Vector, permit: Permit, k: int) -> list[Hit]:
        allowed = self.permitted(permit)
        if not allowed:
            return []
        if np is None:
            return _best(((c, _dot(self.vectors[c], vector)) for c in allowed), k)
        if self._matrix is None:
            order = list(self.vectors)
            stacked = np.asarray([self.vectors[c] for c in order], dtype=np.float32)
            self._matrix = {c: i for i, c in enumerate(order)}, stacked
        rows, matrix = self._matrix
        scores = matrix[[rows[c] for c in allowed]] @ np.asarray(vector, dtype=np.float32)
        return _best(zip(allowed, scores.tolist(), strict=True), k)

    def sparse(self, tokens: Sequence[str], permit: Permit, k: int) -> list[Hit]:
        lengths = {c: self.lengths[c] for c in self.permitted(permit)}
        counts = {
            t: {c: n for c, n in self.words.get(t, {}).items() if c in lengths} for t in set(tokens)
        }
        return bm25(tokens, counts, lengths, k)


def _dot(one: Vector, two: Vector) -> float:
    return sum(a * b for a, b in zip(one, two, strict=True))


class LocalIndex:
    """The default index. SQLite keeps it, and memory answers from it.

    Another process may write to the same file, so each search checks whether the
    tenant's generation has moved and reads again when it has.
    """

    def __init__(self, db: Database | None = None) -> None:
        self._db = db or Database()
        self._spaces: dict[str, _Namespace] = {}
        self._lock = threading.RLock()

    # --- Storage -----------------------------------------------------------------

    @staticmethod
    def _tables(tenant_id: str) -> tuple[str, str, str]:
        # A table name cannot be a bound parameter, so it is checked instead.
        if not _TENANT.match(tenant_id):
            raise ValueError("unsafe tenant id")
        return tuple(f'"index_{part}_{tenant_id}"' for part in ("documents", "chunks", "state"))  # type: ignore[return-value]

    def _create(self, db: sqlite3.Connection, tenant_id: str) -> tuple[str, str, str]:
        documents, chunks, state = self._tables(tenant_id)
        db.execute(
            f"CREATE TABLE IF NOT EXISTS {documents} (doc_id TEXT PRIMARY KEY, body TEXT NOT NULL)"
        )
        db.execute(
            f"CREATE TABLE IF NOT EXISTS {chunks} (chunk_id TEXT PRIMARY KEY, doc_id TEXT NOT NULL,"
            " position INTEGER, heading TEXT, text TEXT, vector BLOB NOT NULL)"
        )
        db.execute(f"CREATE TABLE IF NOT EXISTS {state} (generation INTEGER, model_id TEXT)")
        if not db.execute(f"SELECT 1 FROM {state}").fetchone():
            db.execute(f"INSERT INTO {state} VALUES (0, '')")
        return documents, chunks, state

    def _change(self, tenant_id: str, work: Callable[[sqlite3.Connection, str, str], int]) -> int:
        def run(db: sqlite3.Connection) -> int:
            documents, chunks, state = self._create(db, tenant_id)
            changed = work(db, documents, chunks)
            db.execute(f"UPDATE {state} SET generation = generation + 1")
            return changed

        return self._db.write(run)

    def _space(self, tenant_id: str) -> _Namespace:
        """The tenant's documents as they are now. An unknown tenant has none."""
        documents, chunks, state = self._tables(tenant_id)
        exists = self._db.query("SELECT 1 FROM sqlite_master WHERE name = ?", (state.strip('"'),))
        if not exists:
            return _Namespace()
        ((generation, model_id),) = self._db.query(f"SELECT generation, model_id FROM {state}")
        held = self._spaces.get(tenant_id)
        if held and held.generation == generation:
            return held
        fresh = _Namespace(generation=generation, model_id=model_id)
        stored = [
            StoredDocument.model_validate_json(body)
            for (body,) in self._db.query(f"SELECT body FROM {documents} ORDER BY doc_id")
        ]
        rows: dict[str, list[tuple[Any, ...]]] = {}
        for row in self._db.query(
            f"SELECT doc_id, chunk_id, position, heading, text, vector FROM {chunks}"
            " ORDER BY doc_id, position"
        ):
            rows.setdefault(row[0], []).append(row)
        for document in stored:
            fresh.add(
                document,
                (
                    (
                        Chunk(
                            chunk_id=chunk_id,
                            position=position,
                            heading=heading,
                            text=text,
                            meta=document.meta,
                        ),
                        array("f", vector),
                    )
                    for _, chunk_id, position, heading, text, vector in rows.get(
                        document.meta.doc_id, []
                    )
                ),
            )
        self._spaces[tenant_id] = fresh
        return fresh

    async def _reading[T](self, tenant_id: str, work: Callable[[_Namespace], T]) -> T:
        def run() -> T:
            with self._lock:
                return work(self._space(tenant_id))

        return await asyncio.to_thread(run)

    # --- Writing -----------------------------------------------------------------

    async def put(
        self,
        tenant_id: str,
        document: StoredDocument,
        chunks: Sequence[Chunk],
        vectors: Sequence[Vector],
        *,
        model_id: str,
    ) -> None:
        doc_id = document.meta.doc_id

        def work(db: sqlite3.Connection, documents: str, table: str) -> int:
            state = self._tables(tenant_id)[2]
            ((held, count),) = db.execute(
                f"SELECT model_id, (SELECT count(*) FROM {documents} WHERE doc_id != ?)"
                f" FROM {state}",
                (doc_id,),
            ).fetchall()
            if count and held != model_id:
                raise IndexStale(f"built with {held}, and this vector comes from {model_id}")
            db.execute(f"UPDATE {state} SET model_id = ?", (model_id,))
            db.execute(f"DELETE FROM {table} WHERE doc_id = ?", (doc_id,))
            db.execute(
                f"INSERT OR REPLACE INTO {documents} VALUES (?, ?)",
                (doc_id, document.model_dump_json()),
            )
            db.executemany(
                f"INSERT INTO {table} VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (c.chunk_id, doc_id, c.position, c.heading, c.text, array("f", v).tobytes())
                    for c, v in zip(chunks, vectors, strict=True)
                ],
            )
            return len(chunks)

        await asyncio.to_thread(self._change, tenant_id, work)

    async def relabel(self, tenant_id: str, meta: DocumentMeta) -> None:
        def work(db: sqlite3.Connection, documents: str, table: str) -> int:
            row = db.execute(
                f"SELECT body FROM {documents} WHERE doc_id = ?", (meta.doc_id,)
            ).fetchone()
            if row is None:
                return 0
            stored = StoredDocument.model_validate_json(row[0])
            body = stored.model_copy(update={"meta": meta}).model_dump_json()
            return db.execute(
                f"UPDATE {documents} SET body = ? WHERE doc_id = ?", (body, meta.doc_id)
            ).rowcount

        await asyncio.to_thread(self._change, tenant_id, work)

    async def remove(self, tenant_id: str, doc_id: str) -> int:
        def work(db: sqlite3.Connection, documents: str, table: str) -> int:
            db.execute(f"DELETE FROM {documents} WHERE doc_id = ?", (doc_id,))
            return db.execute(f"DELETE FROM {table} WHERE doc_id = ?", (doc_id,)).rowcount

        return await asyncio.to_thread(self._change, tenant_id, work)

    # --- Reading -----------------------------------------------------------------

    async def documents(self, tenant_id: str) -> dict[str, StoredDocument]:
        return await self._reading(tenant_id, lambda s: dict(s.documents))

    async def chunks(self, tenant_id: str, chunk_ids: Sequence[str]) -> list[Chunk]:
        return await self._reading(
            tenant_id, lambda s: [s.chunks[c] for c in chunk_ids if c in s.chunks]
        )

    async def dense(
        self, tenant_id: str, vector: Vector, permit: Permit, k: int, *, model_id: str
    ) -> list[Hit]:
        def work(space: _Namespace) -> list[Hit]:
            if space.documents and space.model_id != model_id:
                raise IndexStale(f"built with {space.model_id}, and the query used {model_id}")
            return space.dense(vector, permit, k)

        return await self._reading(tenant_id, work)

    async def sparse(
        self, tenant_id: str, tokens: Sequence[str], permit: Permit, k: int
    ) -> list[Hit]:
        return await self._reading(tenant_id, lambda s: s.sparse(tokens, permit, k))
