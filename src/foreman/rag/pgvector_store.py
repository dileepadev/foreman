"""The same index in PostgreSQL, with one schema per tenant.

Scans exactly, with no approximate index. An approximate one picks its candidates
first and filters them after, so a caller who may see few documents gets back fewer
than exist. At the sizes this is meant for, an exact scan of what is permitted is
quick enough. See ``docs/retrieval.md`` section 5.
"""

from __future__ import annotations

import asyncio
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import SecretStr

from foreman.models.knowledge import Chunk, DocumentMeta
from foreman.rag.chunker import search_text
from foreman.rag.index import K1, B, Hit, IndexStale, Permit, StoredDocument, Vector
from foreman.rag.tokens import tokenise

__all__ = ["PgVectorIndex"]

_TIMEOUT = 10.0


def _literal(vector: Vector) -> str:
    return "[" + ",".join(repr(float(v)) for v in vector) + "]"


#: The same sums as ``bm25`` in ``index.py``, done where the rows are. ``seen`` comes first:
#: how rare a word is and how long a chunk usually is are counted over that and nothing else.
_BM25 = """
WITH seen AS MATERIALIZED (
    SELECT chunk_id, length FROM {schema}.chunks WHERE doc_id = ANY(%(docs)s)
), size AS (
    SELECT count(*)::float8 AS chunks,
           coalesce(nullif(sum(length)::float8 / nullif(count(*), 0), 0), 1) AS average
    FROM seen
), hits AS MATERIALIZED (
    SELECT w.word, w.chunk_id, w.n::float8 AS n, seen.length
    FROM {schema}.words w JOIN seen USING (chunk_id) WHERE w.word = ANY(%(words)s)
), rarity AS (
    SELECT word, ln(1 + (size.chunks - count(*) + 0.5) / (count(*) + 0.5)) AS weight
    FROM hits CROSS JOIN size GROUP BY word, size.chunks
)
SELECT hits.chunk_id,
       sum(rarity.weight * hits.n * (%(k1)s::float8 + 1)
           / (hits.n + %(k1)s::float8
              * (1 - %(b)s::float8 + %(b)s::float8 * hits.length / size.average))
           ORDER BY hits.word) AS score
FROM hits JOIN rarity USING (word) CROSS JOIN size
GROUP BY hits.chunk_id
ORDER BY score DESC, hits.chunk_id
LIMIT %(k)s
"""


class PgVectorIndex:
    def __init__(self, url: SecretStr) -> None:
        self._url = url
        self._connection: Any = None
        self._lock = asyncio.Lock()
        self._known: set[str] = set()

    # --- Connection --------------------------------------------------------------

    async def _connect(self) -> Any:
        if self._connection is None or self._connection.closed:
            import psycopg

            self._connection = await psycopg.AsyncConnection.connect(
                self._url.get_secret_value(),
                autocommit=True,
                connect_timeout=5,
                options=f"-c statement_timeout={int(_TIMEOUT * 1000)}",
            )
            await self._connection.execute("CREATE EXTENSION IF NOT EXISTS vector")
        return self._connection

    async def close(self) -> None:
        if self._connection is not None:
            await self._connection.close()

    @staticmethod
    def _schema(tenant_id: str) -> str:
        # A schema name cannot be a bound parameter, so it is checked instead.
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", tenant_id):
            raise ValueError("unsafe tenant id")
        return f'"foreman_{tenant_id}"'

    async def _prepare(self, db: Any, tenant_id: str) -> str:
        schema = self._schema(tenant_id)
        if tenant_id not in self._known:
            # COLLATE "C" is byte order. An ID needs no other, and sorting by the rules of a
            # language takes ten times as long.
            await db.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
            await db.execute(
                f"CREATE TABLE IF NOT EXISTS {schema}.documents"
                ' (doc_id text COLLATE "C" PRIMARY KEY,'
                " model_id text NOT NULL, body jsonb NOT NULL)"
            )
            await db.execute(
                f"CREATE TABLE IF NOT EXISTS {schema}.chunks ("
                'chunk_id text COLLATE "C" PRIMARY KEY, doc_id text COLLATE "C" NOT NULL'
                f" REFERENCES {schema}.documents ON DELETE CASCADE,"
                " position int NOT NULL, heading text NOT NULL, text text NOT NULL,"
                " length int NOT NULL, vector vector NOT NULL)"
            )
            await db.execute(
                f'CREATE TABLE IF NOT EXISTS {schema}.words (word text COLLATE "C" NOT NULL,'
                f' chunk_id text COLLATE "C" NOT NULL REFERENCES {schema}.chunks ON DELETE CASCADE,'
                " n int NOT NULL, PRIMARY KEY (word, chunk_id))"
            )
            # Without these, taking out a document reads the whole table for each chunk.
            await db.execute(f"CREATE INDEX IF NOT EXISTS chunk_doc ON {schema}.chunks (doc_id)")
            await db.execute(f"CREATE INDEX IF NOT EXISTS word_chunk ON {schema}.words (chunk_id)")
            self._known.add(tenant_id)
        return schema

    async def _fetch(
        self, db: Any, sql: str, args: Sequence[Any] | Mapping[str, Any] = ()
    ) -> list[Any]:
        cursor = await db.execute(sql, args)
        rows: list[Any] = await cursor.fetchall()
        return rows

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
        async with self._lock:
            db = await self._connect()
            async with db.transaction():
                schema = await self._prepare(db, tenant_id)
                other = await self._fetch(
                    db,
                    f"SELECT model_id FROM {schema}.documents"
                    " WHERE doc_id <> %s AND model_id <> %s LIMIT 1",
                    (doc_id, model_id),
                )
                if other:
                    raise IndexStale(
                        f"built with {other[0][0]}, and this vector comes from {model_id}"
                    )
                await db.execute(f"DELETE FROM {schema}.documents WHERE doc_id = %s", (doc_id,))
                await db.execute(
                    f"INSERT INTO {schema}.documents VALUES (%s, %s, %s)",
                    (doc_id, model_id, document.model_dump_json()),
                )
                async with db.cursor() as cursor:
                    counted = [Counter(tokenise(search_text(c))) for c in chunks]
                    await cursor.executemany(
                        f"INSERT INTO {schema}.chunks VALUES (%s, %s, %s, %s, %s, %s, %s::vector)",
                        [
                            (
                                c.chunk_id,
                                doc_id,
                                c.position,
                                c.heading,
                                c.text,
                                words.total(),
                                _literal(v),
                            )
                            for c, v, words in zip(chunks, vectors, counted, strict=True)
                        ],
                    )
                    copy = f"COPY {schema}.words (word, chunk_id, n) FROM STDIN"
                    async with cursor.copy(copy) as rows:
                        for c, words in zip(chunks, counted, strict=True):
                            for word, n in words.items():
                                await rows.write_row((word, c.chunk_id, n))

    async def relabel(self, tenant_id: str, meta: DocumentMeta) -> None:
        async with self._lock:
            db = await self._connect()
            schema = await self._prepare(db, tenant_id)
            await db.execute(
                f"UPDATE {schema}.documents SET body = jsonb_set(body, '{{meta}}', %s::jsonb)"
                " WHERE doc_id = %s",
                (meta.model_dump_json(), meta.doc_id),
            )

    async def remove(self, tenant_id: str, doc_id: str) -> int:
        async with self._lock:
            db = await self._connect()
            async with db.transaction():
                schema = await self._prepare(db, tenant_id)
                ((held,),) = await self._fetch(
                    db, f"SELECT count(*) FROM {schema}.chunks WHERE doc_id = %s", (doc_id,)
                )
                await db.execute(f"DELETE FROM {schema}.documents WHERE doc_id = %s", (doc_id,))
        return int(held)

    # --- Reading -----------------------------------------------------------------

    async def _documents(self, db: Any, schema: str) -> dict[str, tuple[str, StoredDocument]]:
        rows = await self._fetch(
            db, f"SELECT doc_id, model_id, body FROM {schema}.documents ORDER BY doc_id"
        )
        return {d: (model, StoredDocument.model_validate(body)) for d, model, body in rows}

    async def documents(self, tenant_id: str) -> dict[str, StoredDocument]:
        async with self._lock:
            db = await self._connect()
            schema = await self._prepare(db, tenant_id)
            return {d: stored for d, (_, stored) in (await self._documents(db, schema)).items()}

    async def _permitted(self, db: Any, schema: str, permit: Permit, model_id: str) -> list[str]:
        """Documents this caller may see. One definition of that, shared with the local index."""
        held = await self._documents(db, schema)
        if model_id and any(model != model_id for model, _ in held.values()):
            raise IndexStale(f"built with another model, and the query used {model_id}")
        return [d for d, (_, stored) in held.items() if permit.allows(stored.meta)]

    async def chunks(self, tenant_id: str, chunk_ids: Sequence[str]) -> list[Chunk]:
        async with self._lock:
            db = await self._connect()
            schema = await self._prepare(db, tenant_id)
            rows = await self._fetch(
                db,
                f"SELECT c.chunk_id, c.position, c.heading, c.text, d.body->'meta'"
                f" FROM {schema}.chunks c JOIN {schema}.documents d USING (doc_id)"
                " WHERE c.chunk_id = ANY(%s)",
                (list(chunk_ids),),
            )
        found = {
            chunk_id: Chunk(
                chunk_id=chunk_id,
                position=position,
                heading=heading,
                text=text,
                meta=DocumentMeta.model_validate(meta),
            )
            for chunk_id, position, heading, text, meta in rows
        }
        return [found[c] for c in chunk_ids if c in found]

    async def dense(
        self, tenant_id: str, vector: Vector, permit: Permit, k: int, *, model_id: str
    ) -> list[Hit]:
        async with self._lock:
            db = await self._connect()
            schema = await self._prepare(db, tenant_id)
            allowed = await self._permitted(db, schema, permit, model_id)
            rows = await self._fetch(
                db,
                f"SELECT chunk_id, score FROM (SELECT chunk_id, -(vector <#> %s::vector) AS score"
                f" FROM {schema}.chunks WHERE doc_id = ANY(%s)) s"
                " WHERE score > 0 ORDER BY score DESC, chunk_id LIMIT %s",
                (_literal(vector), allowed, k),
            )
        return [(chunk_id, float(score)) for chunk_id, score in rows]

    async def sparse(
        self, tenant_id: str, tokens: Sequence[str], permit: Permit, k: int
    ) -> list[Hit]:
        async with self._lock:
            db = await self._connect()
            schema = await self._prepare(db, tenant_id)
            allowed = await self._permitted(db, schema, permit, "")
            rows = await self._fetch(
                db,
                _BM25.format(schema=schema),
                {"docs": allowed, "words": sorted(set(tokens)), "k1": K1, "b": B, "k": k},
            )
        return [(chunk_id, float(score)) for chunk_id, score in rows]
