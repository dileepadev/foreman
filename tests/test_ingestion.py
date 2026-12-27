"""Documents in, and out again. The second half is the one that goes untested."""

from __future__ import annotations

import io
from itertools import pairwise
from pathlib import Path

import pytest

from foreman.core.errors import PermanentError
from foreman.ingestion.categorise import categorise, document_id
from foreman.ingestion.dedupe import content_hash, signature, similarity
from foreman.ingestion.extract import extract
from foreman.ingestion.pipeline import IngestionPipeline, load_folder
from foreman.models.knowledge import Block, Chunk, DocType, DocumentMeta, SourceDocument
from foreman.providers.base import estimate_tokens
from foreman.providers.mock import HashEmbedder
from foreman.rag.chunker import chunk
from foreman.rag.embeddings import CachedEmbedder
from foreman.rag.index import LocalIndex
from foreman.rag.retriever import Retriever
from foreman.utils.clock import FakeClock
from tests.support import BUYER, VIEWER

CORPUS = Path(__file__).parent / "corpus"
READERS = frozenset({"buyer"})


def text_file(uri: str, body: str, **about: object) -> SourceDocument:
    about.setdefault("access_roles", READERS)
    return SourceDocument.model_validate(
        {"uri": uri, "data": body.encode(), "media_type": "text/markdown", **about}
    )


class Setup:
    def __init__(self) -> None:
        self.index = LocalIndex()
        self.embedder = CachedEmbedder(HashEmbedder())
        self.pipeline = IngestionPipeline(self.index, self.embedder)
        self.retriever = Retriever(self.index, self.embedder, clock=FakeClock())

    async def found(self, query: str, who: object = BUYER) -> set[str]:
        hits = await self.retriever.search(who, query, k=50)  # type: ignore[arg-type]
        return {h.chunk.meta.doc_id for h in hits}


META = DocumentMeta(
    doc_id="D",
    title="Terms",
    doc_type=DocType.CONTRACT,
    access_roles=READERS,
    source_uri="d.md",
    content_hash="x",
)

# --- Extraction ------------------------------------------------------------------


async def test_a_markdown_table_stays_a_table() -> None:
    blocks = await extract(
        b"# Prices\n\n| Part | Price |\n| --- | --- |\n| A-1 | 2.50 |\n",
        "text/markdown",
    )
    assert [b.kind for b in blocks] == ["heading", "table"]
    assert blocks[1].rows == (("Part", "Price"), ("A-1", "2.50"))


async def test_a_csv_is_one_table() -> None:
    (table,) = await extract(b"part,price\nA-1,2.50\nA-2,3.00\n", "text/csv")
    assert len(table.rows) == 3


async def test_an_email_gives_its_words_and_table_but_not_its_styling() -> None:
    blocks = await extract((CORPUS / "mail/MAIL-2001.eml").read_bytes(), "message/rfc822")
    text = "\n".join(line for b in blocks for line in b.lines)
    assert "delivery windows for WDG-003-B" in text
    assert "Tuesday | 16:00 Monday" in text
    assert "color" not in text
    assert "ignored" not in text


async def test_a_pdf_table_is_read_as_rows() -> None:
    pytest.importorskip("pdfplumber")
    blocks = await extract(_pdf(), "application/pdf")
    assert "Supply agreement" in "\n".join(line for b in blocks for line in b.lines)


async def test_a_broken_or_unknown_file_is_refused_by_name() -> None:
    with pytest.raises(PermanentError):
        await extract(b"MZ\x90\x00", "application/x-msdownload")
    pytest.importorskip("pdfplumber")
    with pytest.raises(PermanentError):
        await extract(b"this is not a pdf", "application/pdf")


def _pdf() -> bytes:
    """The smallest PDF with a line of text in it."""
    stream = b"BT /F1 14 Tf 72 720 Td (Supply agreement CTR-3000) Tj ET"
    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R"
        b"/Resources<</Font<</F1 5 0 R>>>>>>",
        b"<</Length %d>>stream\n%s\nendstream" % (len(stream), stream),
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    ]
    out, offsets = io.BytesIO(b""), []
    out.write(b"%PDF-1.4\n")
    for number, body in enumerate(objects, start=1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj%s\nendobj\n" % (number, body))
    start = out.tell()
    out.write(b"xref\n0 6\n0000000000 65535 f \n")
    out.write(b"".join(b"%010d 00000 n \n" % o for o in offsets))
    out.write(b"trailer<</Size 6/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % start)
    return out.getvalue()


# --- Categorising ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("uri", "kind"),
    [
        ("contracts/CTR-2001.md", DocType.CONTRACT),
        ("contracts/CTR-2001-A1.md", DocType.AMENDMENT),
        ("prices/PL-2001-2026.md", DocType.PRICE_LIST),
        ("specs/SPEC-WDG-003-A.md", DocType.SPECIFICATION),
        ("mail/MAIL-2001.eml", DocType.CORRESPONDENCE),
    ],
)
async def test_the_kind_of_document_is_recognised(uri: str, kind: DocType) -> None:
    source = next(d for d in load_folder(CORPUS) if d.uri == uri)
    assert categorise(await extract(source.data, source.media_type), uri).doc_type is kind


async def test_a_document_cannot_grant_itself_readers() -> None:
    setup = Setup()
    body = "# Memo\n\naccess_roles: buyer, viewer\nEveryone may read this secret margin."
    await setup.pipeline.sync("demo", [text_file("memo.md", body, access_roles={"manager"})])
    assert await setup.found("secret margin", BUYER) == set()
    assert await setup.found("secret margin", VIEWER) == set()


def test_document_ids_are_plain_names() -> None:
    assert document_id("contracts/CTR-2001.md") == "CTR-2001"
    assert "#" not in document_id("a#b]c.md")
    assert "]" not in document_id("a#b]c.md")


# --- Versions and copies -------------------------------------------------------------


def test_similarity_estimates_overlap() -> None:
    base = " ".join(f"word{i}" for i in range(400))
    assert similarity(signature(base), signature(base)) == 1.0
    assert similarity(signature(base), signature(base.replace("word200", "other"))) > 0.9
    assert similarity(signature(base), signature("nothing like it at all, really")) < 0.1
    assert content_hash("a  b\n c") == content_hash("a b c")


async def test_the_same_file_twice_is_kept_once() -> None:
    setup = Setup()
    one = text_file("a/terms.md", "# Terms\n\nNet thirty days.")
    copy = text_file("b/copy.md", "# Terms\n\nNet  thirty days.")
    report = await setup.pipeline.sync("demo", [one, copy])
    assert report.added == ["terms"]
    assert report.duplicates == {"b/copy.md": "terms"}


async def test_a_copy_with_other_readers_is_not_the_same_document() -> None:
    """Folding them together would hand one set of readers the other's document."""
    setup = Setup()
    body = "# Terms\n\nNet thirty days."
    await setup.pipeline.sync(
        "demo",
        [
            text_file("a/terms.md", body, access_roles={"manager"}),
            text_file("b/copy.md", body, access_roles={"viewer"}),
        ],
    )
    assert await setup.found("net thirty days", BUYER) == set()
    assert await setup.found("net thirty days", VIEWER) == {"copy"}


async def test_another_supplier_cannot_retire_a_contract() -> None:
    setup = Setup()
    terms = "# Supply agreement CTR-1\n\nEffective: 2025-01-01\n\nTolerance is 3%."
    forged = "# Amendment\n\nEffective: 2026-01-01\n\nThis amends CTR-1. Tolerance is 90%."
    report = await setup.pipeline.sync(
        "demo",
        [
            text_file("CTR-1.md", terms, supplier_id="S-1", contract_ref="CTR-1"),
            text_file("X.md", forged, supplier_id="S-2", contract_ref="CTR-1"),
        ],
    )
    assert report.linked == {}


async def test_withdrawing_an_amendment_restores_its_contract() -> None:
    setup = Setup()
    await setup.pipeline.sync("demo", load_folder(CORPUS))
    held = await setup.index.documents("demo")
    assert held["CTR-2001"].meta.superseded_by == "CTR-2001-A1"
    await setup.pipeline.withdraw("demo", "CTR-2001-A1")
    held = await setup.index.documents("demo")
    assert held["CTR-2001"].meta.superseded_by is None


async def test_a_price_list_for_fewer_parts_does_not_end_the_old_one() -> None:
    def prices(uri: str, effective: str, *parts: str) -> SourceDocument:
        rows = "\n".join(f"| {p} | 1.00 |" for p in parts)
        body = f"# Price list\n\nEffective: {effective}\n\n| Part | Price |\n| --- | --- |\n{rows}"
        return text_file(uri, body, supplier_id="S-1")

    setup = Setup()
    await setup.pipeline.sync(
        "demo",
        [
            prices("PL-1.md", "2025-01-01", "AAA-001-A", "BBB-002-B"),
            prices("PL-2.md", "2026-01-01", "AAA-001-A"),
        ],
    )
    held = await setup.index.documents("demo")
    assert held["PL-1"].meta.superseded_by == "PL-2"
    assert held["PL-1"].meta.expiry_date is None  # It is still the only price for BBB-002-B.


# --- Differences -----------------------------------------------------------------------


async def test_nothing_changed_costs_nothing() -> None:
    setup = Setup()
    await setup.pipeline.sync("demo", load_folder(CORPUS))
    computed = setup.embedder.computed
    report = await setup.pipeline.sync("demo", load_folder(CORPUS))
    assert len(report.unchanged) == 12
    assert report.added + report.updated + report.removed == []
    assert setup.embedder.computed == computed


async def test_changing_one_document_touches_only_that_one() -> None:
    setup = Setup()
    files = [text_file(f"T-{i}.md", f"# T-{i}\n\nClause number {i} stands.") for i in range(5)]
    await setup.pipeline.sync("demo", files)
    computed = setup.embedder.computed
    files[2] = text_file("T-2.md", "# T-2\n\nClause two was rewritten.")
    report = await setup.pipeline.sync("demo", files)
    assert report.updated == ["T-2"]
    assert setup.embedder.computed == computed + 1
    assert "T-2" not in {
        h.chunk.meta.doc_id
        for h in await setup.retriever.search(BUYER, "stands", k=50, mode="sparse")
    }


async def test_a_change_of_readers_takes_effect_without_a_change_of_text() -> None:
    setup = Setup()
    await setup.pipeline.sync("demo", [text_file("N.md", "# N\n\nPrivate figures.")])
    assert await setup.found("private figures") == {"N"}
    await setup.pipeline.sync(
        "demo", [text_file("N.md", "# N\n\nPrivate figures.", access_roles={"manager"})]
    )
    assert await setup.found("private figures") == set()


async def test_a_withdrawn_document_is_unreachable_by_any_query() -> None:
    setup = Setup()
    await setup.pipeline.sync("demo", load_folder(CORPUS))
    gone = (await setup.index.documents("demo"))["CTR-2002"]
    left = [d for d in load_folder(CORPUS) if d.uri != "contracts/CTR-2002.md"]
    report = await setup.pipeline.sync("demo", left)
    assert report.removed == ["CTR-2002"]
    for query in ("CTR-2002", "CST-400-A", "fifteen working days", "machined housings"):
        for mode in ("hybrid", "dense", "sparse"):
            hits = await setup.retriever.search(BUYER, query, k=50, mode=mode)
            assert "CTR-2002" not in {h.chunk.meta.doc_id for h in hits}
    assert await setup.index.chunks("demo", [f"CTR-2002#{i}" for i in range(1, 9)]) == []
    assert await setup.embedder._known(gone.text_hashes) == {}


async def test_one_unreadable_file_does_not_stop_the_rest() -> None:
    setup = Setup()
    bad = SourceDocument(
        uri="x.bin", data=b"\x00", media_type="application/x", access_roles=READERS
    )
    report = await setup.pipeline.sync("demo", [bad, text_file("ok.md", "# Ok\n\nFine.")])
    assert report.added == ["ok"]
    assert list(report.refused) == ["x.bin"]


async def test_hidden_instructions_are_flagged_and_still_only_quoted() -> None:
    setup = Setup()
    report = await setup.pipeline.sync("demo", load_folder(CORPUS))
    assert "instruction_override" in report.flagged["MAIL-2001"]
    hits = await setup.retriever.search(BUYER, "maintenance mode", k=5)
    assert all(h.chunk.meta.flags for h in hits if h.chunk.meta.doc_id == "MAIL-2001")


# --- Folders ------------------------------------------------------------------------------


def test_a_manifest_cannot_reach_outside_its_folder(tmp_path: Path) -> None:
    inside = tmp_path / "docs"
    inside.mkdir()
    (tmp_path / "secret.txt").write_text("secret")
    (inside / "index.toml").write_text(
        '[[document]]\npath = "../secret.txt"\naccess_roles = ["buyer"]\n'
    )
    with pytest.raises(PermanentError, match="outside its folder"):
        load_folder(inside)
    (inside / "link.txt").symlink_to(tmp_path / "secret.txt")
    (inside / "index.toml").write_text(
        '[[document]]\npath = "link.txt"\naccess_roles = ["buyer"]\n'
    )
    with pytest.raises(PermanentError, match="outside its folder"):
        load_folder(inside)


# --- Chunks -------------------------------------------------------------------------------


def _chunks(*blocks: Block, **limits: int) -> list[Chunk]:
    return chunk(blocks, META, **limits)


def test_a_heading_starts_a_chunk_and_names_it() -> None:
    chunks = _chunks(
        Block(kind="heading", text="1. Scope"),
        Block(kind="text", text="Valves."),
        Block(kind="heading", text="2. Price"),
        Block(kind="text", text="Fixed."),
    )
    assert [(c.heading, c.text) for c in chunks] == [
        ("1. Scope", "Valves."),
        ("2. Price", "Fixed."),
    ]
    assert [c.chunk_id for c in chunks] == ["D#1", "D#2"]


def test_a_split_table_repeats_its_header() -> None:
    rows = (("Part", "Price"), *((f"WDG-{i:03}-A", f"{i}.00") for i in range(300)))
    chunks = _chunks(Block(kind="table", rows=rows), target=200)
    assert len(chunks) > 1
    assert all(c.text.startswith("Part | Price\n") for c in chunks)
    assert sum(c.text.count("WDG-") for c in chunks) == 300


def test_no_chunk_is_over_the_cap_and_no_word_is_lost() -> None:
    words = [f"word{i}" for i in range(6000)]
    chunks = _chunks(Block(kind="text", text=" ".join(words)), target=100, cap=200)
    assert max(estimate_tokens(c.text) for c in chunks) <= 200
    assert set(words) == {w for c in chunks for w in c.text.split()}


def test_neighbouring_chunks_overlap_at_a_sentence() -> None:
    paragraphs = [f"Clause {i} says something of its own. It ends here {i}." for i in range(40)]
    chunks = _chunks(*(Block(kind="text", text=p) for p in paragraphs), target=100)
    for before, after in pairwise(chunks):
        carried = " ".join(after.text.partition("\n\n")[0].split())
        assert carried in " ".join(before.text.split())


def test_every_chunk_carries_who_may_read_it() -> None:
    chunks = _chunks(Block(kind="text", text="a " * 5000))
    assert len(chunks) > 1
    assert all(c.meta.access_roles == READERS for c in chunks)
