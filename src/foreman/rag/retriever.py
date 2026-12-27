"""Two searches that fail in opposite ways, combined by rank.

Embeddings find a clause worded differently and cannot tell two part numbers apart.
Keywords do the reverse. Their scores are not comparable, so only positions are used.

See ``docs/retrieval.md`` section 4.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict

from foreman.models.knowledge import Chunk, DocType, Passage
from foreman.models.tenancy import Principal
from foreman.obs.tracing import SpanKind, Tracer
from foreman.rag.embeddings import CachedEmbedder
from foreman.rag.index import Hit, Permit, SearchIndex
from foreman.rag.tokens import identifiers, tokenise
from foreman.utils.clock import Clock, SystemClock

__all__ = ["Reranker", "Retrieved", "Retriever", "as_passage", "fuse"]

RRF_K = 60
POOL = 50
#: Weight of the ranking that holds only chunks containing the very identifier asked
#: about. At 4, the last of them (4/110) still beats the best of the rest (2/61), so a
#: near-miss part number can never push the right one out.
NAMED = 4.0
Mode = Literal["hybrid", "dense", "sparse"]


class Retrieved(BaseModel):
    model_config = ConfigDict(frozen=True)

    chunk: Chunk
    score: float
    dense_rank: int | None = None
    sparse_rank: int | None = None


class Reranker(Protocol):
    """Reads each candidate beside the question. Costs a call per candidate, so off by default."""

    async def rerank(self, query: str, found: Sequence[Retrieved]) -> list[Retrieved]: ...


def fuse(rankings: Sequence[tuple[Sequence[Hit], float]], *, k: int = RRF_K) -> list[Hit]:
    """Reciprocal rank fusion: ``weight / (k + rank)``, added up over the rankings."""
    scores: dict[str, float] = {}
    for hits, weight in rankings:
        for rank, (chunk_id, _) in enumerate(hits, start=1):
            scores[chunk_id] = scores.get(chunk_id, 0.0) + weight / (k + rank)
    return sorted(scores.items(), key=lambda h: (-h[1], h[0]))


class Retriever:
    def __init__(
        self,
        index: SearchIndex,
        embedder: CachedEmbedder,
        *,
        clock: Clock | None = None,
        tracer: Tracer | None = None,
        reranker: Reranker | None = None,
    ) -> None:
        self._index = index
        self._embedder = embedder
        self._clock = clock or SystemClock()
        self._tracer = tracer or Tracer()
        self._reranker = reranker

    async def search(
        self,
        principal: Principal,
        query: str,
        *,
        k: int = 6,
        mode: Mode = "hybrid",
        supplier_id: str | None = None,
        contract_ref: str | None = None,
        doc_types: frozenset[DocType] | None = None,
    ) -> list[Retrieved]:
        """The best chunks this principal may see. For an outsider that is none, not fewer."""
        permit = Permit.of(
            principal,
            self._clock.now().date(),
            supplier_id=supplier_id,
            contract_ref=contract_ref,
            doc_types=doc_types,
        )
        with self._tracer.span(
            SpanKind.RETRIEVAL, "search", mode=mode, k=k, supplier_id=supplier_id
        ) as span:
            tenant = principal.tenant_id

            async def dense() -> list[Hit]:
                if mode == "sparse":
                    return []
                vector = await self._embedder.embed_query(query)
                model = self._embedder.model_id
                return await self._index.dense(tenant, vector, permit, POOL, model_id=model)

            async def sparse() -> list[Hit]:
                if mode == "dense":
                    return []
                return await self._index.sparse(tenant, tokenise(query), permit, POOL)

            async def exact() -> list[Hit]:
                if mode == "dense" or not (named := sorted(identifiers(query))):
                    return []
                return await self._index.sparse(tenant, named, permit, POOL)

            by_meaning, by_word, by_name = await asyncio.gather(dense(), sparse(), exact())
            fused = fuse([(by_meaning, 1.0), (by_word, 1.0), (by_name, NAMED)])
            wanted = POOL if self._reranker else k
            ranks = [
                {c: r for r, (c, _) in enumerate(hits, start=1)} for hits in (by_meaning, by_word)
            ]
            chunks = {
                c.chunk_id: c
                for c in await self._index.chunks(tenant, [c for c, _ in fused[:wanted]])
            }
            found = [
                Retrieved(
                    chunk=chunks[c],
                    score=score,
                    dense_rank=ranks[0].get(c),
                    sparse_rank=ranks[1].get(c),
                )
                for c, score in fused[:wanted]
                if c in chunks
            ]
            if self._reranker:
                found = (await self._reranker.rerank(query, found))[:k]
            span.set(found=[f.chunk.chunk_id for f in found])
            return found


def as_passage(found: Retrieved) -> Passage:
    meta = found.chunk.meta
    return Passage(
        citation=f"[{found.chunk.chunk_id}]",
        title=meta.title,
        heading=found.chunk.heading,
        text=found.chunk.text,
        effective_date=meta.effective_date.isoformat() if meta.effective_date else None,
        superseded_by=meta.superseded_by,
        flags=meta.flags,
    )
