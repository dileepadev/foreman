"""Files in, a searchable index out, and out again when they are withdrawn.

Works on differences. A file whose words and permissions have not changed costs
nothing, and a file that has gone takes its chunks, its vectors and its graph edges
with it. An index that still answers from a withdrawn contract is worse than none.

See ``docs/retrieval.md`` section 2.
"""

from __future__ import annotations

import asyncio
import hashlib
import mimetypes
import tomllib
from collections.abc import Iterable, Sequence
from datetime import date
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, Field

from foreman.core.errors import PermanentError
from foreman.ingestion.categorise import categorise, document_id, plain_text
from foreman.ingestion.dedupe import content_hash, signature, similarity
from foreman.ingestion.extract import extract
from foreman.models.knowledge import Chunk, DocType, DocumentMeta, SourceDocument
from foreman.rag.chunker import chunk, search_text
from foreman.rag.embeddings import CachedEmbedder, text_hash
from foreman.rag.index import SearchIndex, StoredDocument
from foreman.rag.tokens import identifiers
from foreman.security.injection import scan
from foreman.utils.paths import is_within
from foreman.utils.text import mentions

__all__ = ["DocumentListener", "IngestReport", "IngestionPipeline", "load_folder"]

#: Two documents this alike are versions of one another.
NEAR_DUPLICATE = 0.6
MANIFEST = "index.toml"


class IngestReport(BaseModel):
    added: list[str] = Field(default_factory=list)
    updated: list[str] = Field(default_factory=list)
    unchanged: list[str] = Field(default_factory=list)
    removed: list[str] = Field(default_factory=list)
    #: A copy of a document that is already here, by URI.
    duplicates: dict[str, str] = Field(default_factory=dict)
    #: What could not be read, and why. The rest of the batch goes on.
    refused: dict[str, str] = Field(default_factory=dict)
    linked: dict[str, str] = Field(default_factory=dict)
    flagged: dict[str, tuple[str, ...]] = Field(default_factory=dict)


class DocumentListener(Protocol):
    """Something else built from documents, such as the graph."""

    async def document_added(self, tenant_id: str, chunks: Sequence[Chunk]) -> None: ...

    async def document_removed(self, tenant_id: str, doc_id: str) -> None: ...


class IngestionPipeline:
    def __init__(
        self,
        index: SearchIndex,
        embedder: CachedEmbedder,
        *,
        listeners: Sequence[DocumentListener] = (),
    ) -> None:
        self._index = index
        self._embedder = embedder
        self._listeners = tuple(listeners)

    async def sync(
        self,
        tenant_id: str,
        documents: Iterable[SourceDocument],
        *,
        prune: bool = True,
        rebuild: bool = False,
    ) -> IngestReport:
        """Make the index match these documents. With ``prune``, anything else goes."""
        report = IngestReport()
        stored = await self._index.documents(tenant_id)
        if rebuild:
            for doc_id in stored:
                await self._index.remove(tenant_id, doc_id)
        by_uri = {d.declared.source_uri: d for d in stored.values()}
        by_words = {self._identity(d.declared): d.declared.doc_id for d in stored.values()}
        kept: set[str] = set()

        for source in documents:
            try:
                blocks = await extract(source.data, source.media_type)
            except PermanentError as exc:
                report.refused[source.uri] = str(exc)
                continue
            text = plain_text(blocks)
            about = categorise(blocks, source.uri)
            before = by_uri.get(source.uri)
            doc_id = before.declared.doc_id if before else self._free_id(source.uri, stored, kept)
            declared = DocumentMeta(
                doc_id=doc_id,
                title=about.title,
                doc_type=about.doc_type,
                access_roles=source.access_roles,
                supplier_id=source.supplier_id,
                contract_ref=source.contract_ref,
                effective_date=about.effective_date,
                expiry_date=about.expiry_date,
                source_uri=source.uri,
                content_hash=content_hash(text),
                flags=tuple(sorted({f.kind for f in scan(text)})),
            )
            twin = by_words.get(self._identity(declared))
            if twin and twin != doc_id:
                report.duplicates[source.uri] = twin
                if before is None:
                    continue
            kept.add(doc_id)
            by_words[self._identity(declared)] = doc_id
            if declared.flags:
                report.flagged[doc_id] = declared.flags
            if before and before.declared == declared and not rebuild:
                report.unchanged.append(doc_id)
                continue

            chunks = chunk(blocks, declared)
            texts = [search_text(c) for c in chunks]
            document = StoredDocument(
                meta=declared,
                declared=declared,
                signature=await asyncio.to_thread(signature, text),
                amends=about.amends,
                names=frozenset(identifiers(text) - identifiers(about.title)),
                text_hashes=tuple(text_hash(t) for t in texts),
            )
            vectors = await self._embedder.embed(texts)
            if before:
                await self._withdrawn(tenant_id, before, keep=set(document.text_hashes))
            await self._index.put(
                tenant_id, document, chunks, vectors, model_id=self._embedder.model_id
            )
            for listener in self._listeners:
                await listener.document_added(tenant_id, chunks)
            (report.updated if before else report.added).append(doc_id)

        if prune:
            for doc_id in sorted(stored.keys() - kept):
                await self.withdraw(tenant_id, doc_id)
                report.removed.append(doc_id)
        report.linked = await self._link(tenant_id)
        return report

    async def withdraw(self, tenant_id: str, doc_id: str) -> bool:
        """Take a document out of everything that was built from it."""
        document = (await self._index.documents(tenant_id)).get(doc_id)
        if document is None:
            return False
        await self._index.remove(tenant_id, doc_id)
        await self._withdrawn(tenant_id, document)
        await self._link(tenant_id)
        return True

    async def naming(self, tenant_id: str, entity_id: str) -> dict[str, str]:
        """Documents that mention something, by ID, with where each came from."""
        found: dict[str, str] = {}
        for doc_id, document in (await self._index.documents(tenant_id)).items():
            ids = [f"{doc_id}#{i}" for i in range(1, len(document.text_hashes) + 1)]
            chunks = await self._index.chunks(tenant_id, ids)
            text = "\n".join([document.meta.model_dump_json(), *(search_text(c) for c in chunks)])
            if mentions(text, entity_id):
                found[doc_id] = document.declared.source_uri
        return found

    async def _withdrawn(
        self, tenant_id: str, document: StoredDocument, keep: set[str] | None = None
    ) -> None:
        await self._embedder.forget(set(document.text_hashes) - (keep or set()))
        for listener in self._listeners:
            await listener.document_removed(tenant_id, document.meta.doc_id)

    @staticmethod
    def _identity(meta: DocumentMeta) -> tuple[object, ...]:
        # The same words with other readers is another document, or a copy would widen access.
        return meta.content_hash, meta.access_roles, meta.supplier_id

    @staticmethod
    def _free_id(uri: str, stored: Iterable[str], kept: set[str]) -> str:
        name = document_id(uri)
        if name not in kept and name not in stored:
            return name
        return f"{name}-{hashlib.sha256(uri.encode()).hexdigest()[:6]}"

    # --- Versions ------------------------------------------------------------------

    async def _link(self, tenant_id: str) -> dict[str, str]:
        """Work out which document came after which, from scratch, every time.

        From scratch, because withdrawing an amendment has to bring its contract back.
        """
        stored = await self._index.documents(tenant_id)
        ordered = sorted(
            stored.values(), key=lambda d: (d.declared.effective_date or date.min, d.meta.doc_id)
        )
        links: dict[str, str] = {}
        current = {d.declared.doc_id: d.declared for d in ordered}
        for position, newer in enumerate(ordered):
            older = _predecessor(newer, ordered[:position])
            if older is None:
                continue
            a, b = older.declared.doc_id, newer.declared.doc_id
            links[b] = a
            current[b] = current[b].model_copy(update={"supersedes": a})
            changes: dict[str, object] = {"superseded_by": b}
            if (
                newer.declared.doc_type is DocType.PRICE_LIST
                and newer.declared.effective_date
                and older.names <= newer.names
            ):
                # This one prices everything the old one did, so the old one ends. An
                # amendment does not replace its contract, and both stay in force.
                ends = [newer.declared.effective_date, older.declared.expiry_date]
                changes["expiry_date"] = min(d for d in ends if d)
            current[a] = current[a].model_copy(update=changes)
        for doc_id, meta in current.items():
            if stored[doc_id].meta != meta:
                await self._index.relabel(tenant_id, meta)
        return links


_FAMILY = {DocType.AMENDMENT: DocType.CONTRACT}


def _predecessor(newer: StoredDocument, earlier: Sequence[StoredDocument]) -> StoredDocument | None:
    """The latest earlier version of the same thing from the same supplier, if there is one.

    A document may say what it replaces, and that is only believed inside its own
    supplier's papers. Otherwise anybody's upload could retire anybody's contract.
    """
    mine = newer.declared
    family = _FAMILY.get(mine.doc_type, mine.doc_type)
    for older in reversed(earlier):
        theirs = older.declared
        if (
            mine.supplier_id is None
            or theirs.supplier_id != mine.supplier_id
            or theirs.contract_ref != mine.contract_ref
            or _FAMILY.get(theirs.doc_type, theirs.doc_type) != family
            or theirs.effective_date == mine.effective_date
        ):
            continue
        if newer.amends and newer.amends in (theirs.doc_id, theirs.contract_ref):
            return older
        if family is DocType.PRICE_LIST:
            # Every figure changes from one to the next, so the wording says nothing. The
            # parts they price do.
            if older.names and len(older.names & newer.names) >= len(older.names) / 2:
                return older
            continue
        # Datasheets for two parts are as alike as two versions of one. Only the part
        # number in the title says which it is.
        same_thing = family is not DocType.SPECIFICATION or identifiers(
            theirs.title
        ) == identifiers(mine.title)
        if same_thing and similarity(newer.signature, older.signature) >= NEAR_DUPLICATE:
            return older
    return None


# --- Folders -------------------------------------------------------------------------


def load_folder(folder: Path, *, allowed: Sequence[Path] | None = None) -> list[SourceDocument]:
    """The documents a folder's ``index.toml`` lists, with who may read each of them.

    A file that is not listed has no readers, so it is not loaded. A path that leads
    out of the allowed folders is refused, whatever it is made of.
    """
    roots = list(allowed) if allowed is not None else [folder]
    if not is_within(folder, roots):
        raise PermanentError("that folder is outside the allowed ones")
    entries = tomllib.loads((folder / MANIFEST).read_text(encoding="utf-8")).get("document", [])
    documents = []
    for entry in entries:
        path = folder / entry["path"]
        if not is_within(path, [folder]):
            raise PermanentError(f"{entry['path']} leads outside its folder")
        guessed = mimetypes.guess_type(path.name)[0] or "text/plain"
        documents.append(
            SourceDocument(
                uri=entry["path"],
                data=path.read_bytes(),
                media_type=entry.get("media_type", guessed),
                access_roles=frozenset(entry["access_roles"]),
                supplier_id=entry.get("supplier_id"),
                contract_ref=entry.get("contract_ref"),
            )
        )
    return documents
