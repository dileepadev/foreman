"""A tenant's documents, indexed the first time somebody asks."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from datetime import datetime

from foreman.ingestion.pipeline import IngestionPipeline, IngestReport
from foreman.models.knowledge import Passage, SourceDocument
from foreman.models.tenancy import Principal
from foreman.rag.index import IndexStale
from foreman.rag.retriever import Retriever, as_passage
from foreman.utils.sqlite import Database

__all__ = ["DocumentLibrary"]


class DocumentLibrary:
    """The search behind the ``search_contracts`` tool."""

    name = "documents"

    def __init__(
        self,
        pipeline: IngestionPipeline,
        retriever: Retriever,
        load: Callable[[], Sequence[SourceDocument]],
        *,
        db: Database | None = None,
        k: int = 4,
    ) -> None:
        self._db = db or Database()
        # An erased document is still in the folder it came from, and the next refresh
        # would bring it back.
        self._db.script(
            "CREATE TABLE IF NOT EXISTS withheld_documents"
            " (tenant_id TEXT, uri TEXT, PRIMARY KEY (tenant_id, uri))"
        )
        self._pipeline = pipeline
        self.retriever = retriever
        self._load = load
        self._k = k
        self._ready: dict[str, IngestReport] = {}
        self._lock = asyncio.Lock()

    async def refresh(self, tenant_id: str, *, rebuild: bool = False) -> IngestReport:
        """Bring the index in line with the documents. Costs nothing when nothing changed."""
        rows = await self._db.aquery(
            "SELECT uri FROM withheld_documents WHERE tenant_id = ?", (tenant_id,)
        )
        withheld = {uri for (uri,) in rows}
        found = await asyncio.to_thread(self._load)
        documents = [d for d in found if d.uri not in withheld]
        report = await self._pipeline.sync(tenant_id, documents, rebuild=rebuild)
        self._ready[tenant_id] = report
        return report

    async def ready(self, tenant_id: str) -> IngestReport:
        async with self._lock:
            if tenant_id not in self._ready:
                try:
                    return await self.refresh(tenant_id)
                except IndexStale:
                    # Another embedding model since last time. Its vectors cannot be mixed.
                    return await self.refresh(tenant_id, rebuild=True)
            return self._ready[tenant_id]

    async def search(
        self, principal: Principal, query: str, *, supplier_id: str | None
    ) -> list[Passage]:
        await self.ready(principal.tenant_id)
        found = await self.retriever.search(principal, query, k=self._k, supplier_id=supplier_id)
        return [as_passage(f) for f in found]

    # --- Forgetting ------------------------------------------------------------------

    async def erase_entity(self, tenant_id: str, entity_id: str) -> int:
        """Withdraw each document that names the entity, and keep it withdrawn."""
        named = await self._pipeline.naming(tenant_id, entity_id)
        for doc_id, uri in named.items():
            await self._db.aexecute(
                "INSERT OR IGNORE INTO withheld_documents VALUES (?, ?)", (tenant_id, uri)
            )
            await self._pipeline.withdraw(tenant_id, doc_id)
        return len(named)

    async def mentions_entity(self, tenant_id: str, entity_id: str) -> bool:
        return bool(await self._pipeline.naming(tenant_id, entity_id))

    async def expire(self, tenant_id: str, before: datetime) -> int:
        """Documents have their own dates. Retention of runs does not touch them."""
        return 0
