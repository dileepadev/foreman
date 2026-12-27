"""Documents, the pieces they are cut into, and what a search or a traversal returns."""

from __future__ import annotations

from datetime import date
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "Block",
    "Chunk",
    "DocType",
    "DocumentMeta",
    "ImpactReport",
    "Passage",
    "PassageList",
    "SourceDocument",
]


class Block(BaseModel):
    """One piece of a file, in reading order. A table stays a table."""

    model_config = ConfigDict(frozen=True)

    kind: Literal["heading", "text", "table"]
    text: str = ""
    #: For a table, its rows. The first one is the header.
    rows: tuple[tuple[str, ...], ...] = ()

    @property
    def lines(self) -> list[str]:
        return [" | ".join(row) for row in self.rows] if self.rows else [self.text]


class DocType(StrEnum):
    CONTRACT = "contract"
    AMENDMENT = "amendment"
    PRICE_LIST = "price_list"
    SPECIFICATION = "specification"
    CORRESPONDENCE = "correspondence"
    OTHER = "other"


class SourceDocument(BaseModel):
    """A file, and what the system it came from says about it.

    Who may read it and whose it is come from here. Never from the text: a document
    that could name its own readers could make itself public.
    """

    model_config = ConfigDict(frozen=True)

    uri: str = Field(min_length=1)
    data: bytes = Field(repr=False)
    media_type: str = "text/plain"
    access_roles: frozenset[str] = Field(min_length=1)
    supplier_id: str | None = None
    contract_ref: str | None = None


class DocumentMeta(BaseModel):
    """Everything about a document except its words. Copied onto each of its chunks."""

    model_config = ConfigDict(frozen=True)

    doc_id: str = Field(pattern=r"^[A-Za-z][\w-]{0,63}$")
    title: str
    doc_type: DocType
    access_roles: frozenset[str]
    supplier_id: str | None = None
    contract_ref: str | None = None
    effective_date: date | None = None
    expiry_date: date | None = None
    supersedes: str | None = None
    superseded_by: str | None = None
    source_uri: str
    content_hash: str
    #: Attack shapes found in the text. Search results carry them as a warning.
    flags: tuple[str, ...] = ()

    def in_force(self, on: date) -> bool:
        return (self.effective_date is None or self.effective_date <= on) and (
            self.expiry_date is None or on < self.expiry_date
        )


class Chunk(BaseModel):
    model_config = ConfigDict(frozen=True)

    chunk_id: str
    position: int
    heading: str = ""
    text: str
    #: The whole of the document's metadata. A permission check must not need a join.
    meta: DocumentMeta


class Passage(BaseModel):
    """A cited piece of a document. The text is untrusted, whoever wrote the document."""

    citation: str
    title: str
    #: The clause or section it stands under.
    heading: str = ""
    text: str
    effective_date: str | None = None
    superseded_by: str | None = None
    #: Attack shapes found in the document. The text is quoted either way.
    flags: tuple[str, ...] = ()


class PassageList(BaseModel):
    passages: list[Passage]


class ImpactReport(BaseModel):
    sku: str
    affected: list[str]
    paths: list[str] = Field(default_factory=list)
