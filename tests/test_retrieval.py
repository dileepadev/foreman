"""Retrieval measured on its own, against a corpus that is difficult on purpose.

The targets are the ones in ``docs/retrieval.md`` section 9.
"""

from __future__ import annotations

import os
import random
import time
import tomllib
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import SecretStr

from foreman.ingestion.pipeline import IngestionPipeline, IngestReport, load_folder
from foreman.models.knowledge import Chunk, DocType, DocumentMeta, Passage
from foreman.models.tenancy import Principal
from foreman.providers.base import CallOptions, Message, StepKind, ToolSchema
from foreman.providers.mock import HashEmbedder, MockProvider, Turn
from foreman.rag import index as index_module
from foreman.rag.embeddings import CachedEmbedder
from foreman.rag.generator import ABSTAINED, Generator, check, find_conflicts
from foreman.rag.index import IndexStale, LocalIndex, Permit, SearchIndex, StoredDocument
from foreman.rag.retriever import Mode, Retriever, as_passage, fuse
from foreman.rag.tokens import identifiers, tokenise
from foreman.scenarios.model import competent_model
from foreman.utils.clock import FakeClock
from foreman.utils.sqlite import Database
from tests.support import BUYER, CLERK, MANAGER, STRANGER, VIEWER, p95, quickest

CORPUS = Path(__file__).parent / "corpus"
QUESTIONS = tomllib.loads((CORPUS / "questions.toml").read_text(encoding="utf-8"))["question"]
RESTRICTED = "MARGIN-2001"


class Library:
    def __init__(self, index: SearchIndex, when: datetime | None = None) -> None:
        self.db = Database()
        self.index = index
        self.embedder = CachedEmbedder(HashEmbedder(), self.db)
        self.pipeline = IngestionPipeline(index, self.embedder)
        clock = FakeClock(when) if when else FakeClock()
        self.retriever = Retriever(index, self.embedder, clock=clock)

    async def load(self, tenant: str = "demo") -> IngestReport:
        return await self.pipeline.sync(tenant, load_folder(CORPUS))

    async def documents(
        self,
        question: str,
        *,
        who: Principal = BUYER,
        k: int = 10,
        mode: Mode = "hybrid",
        supplier_id: str | None = None,
    ) -> list[str]:
        """Documents in the order their first chunk was found."""
        found = await self.retriever.search(who, question, k=k, mode=mode, supplier_id=supplier_id)
        return list(dict.fromkeys(f.chunk.meta.doc_id for f in found))


@pytest.fixture(params=["local", "pgvector"])
async def index(request: pytest.FixtureRequest) -> AsyncIterator[SearchIndex]:
    if request.param == "local":
        yield LocalIndex()
        return
    url = os.environ.get("FOREMAN_TEST_PGVECTOR_URL")
    if not url:
        pytest.skip("FOREMAN_TEST_PGVECTOR_URL is not set")
    psycopg = pytest.importorskip("psycopg")
    from foreman.rag.pgvector_store import PgVectorIndex

    async with await psycopg.AsyncConnection.connect(url, autocommit=True) as db:
        for tenant in ("demo", "other", "large"):
            await db.execute(f'DROP SCHEMA IF EXISTS "foreman_{tenant}" CASCADE')
    store = PgVectorIndex(SecretStr(url))
    yield store
    await store.close()


@pytest.fixture
async def library(index: SearchIndex) -> Library:
    built = Library(index)
    await built.load()
    return built


# --- The targets -----------------------------------------------------------------


async def test_recall_and_rank_meet_their_targets(library: Library) -> None:
    recalls, ranks = [], []
    for question in QUESTIONS:
        found = await library.documents(question["ask"])
        expected = question["expect"]
        recalls.append(sum(e in found for e in expected) / len(expected))
        first = min((found.index(e) + 1 for e in expected if e in found), default=0)
        ranks.append(1 / first if first else 0.0)
    assert sum(recalls) / len(recalls) >= 0.90
    assert sum(ranks) / len(ranks) >= 0.70


@pytest.mark.parametrize(
    "question", [q for q in QUESTIONS if q.get("exact")], ids=lambda q: q["ask"]
)
async def test_an_exact_part_number_is_never_missed(
    library: Library, question: dict[str, list[str]]
) -> None:
    found = await library.retriever.search(BUYER, str(question["ask"]), k=5)
    assert question["expect"][0] in {f.chunk.meta.doc_id for f in found}


async def test_dense_search_alone_confuses_part_numbers_and_hybrid_does_not(
    library: Library,
) -> None:
    """The reason there are two searches."""
    parts = ["WDG-003-A", "WDG-003-B", "WDG-013-A"]
    specs = frozenset({DocType.SPECIFICATION})

    async def first(part: str, mode: Mode) -> str:
        found = await library.retriever.search(BUYER, part, k=1, mode=mode, doc_types=specs)
        return found[0].chunk.meta.doc_id

    assert [await first(p, "hybrid") for p in parts] == [f"SPEC-{p}" for p in parts]
    assert [await first(p, "dense") for p in parts] != [f"SPEC-{p}" for p in parts]


async def test_search_is_quick_enough_with_ten_thousand_chunks(index: SearchIndex) -> None:
    library = Library(index)
    rng = random.Random(7)
    words = ["valve", "gasket", "price", "delivery", "tolerance", "motor", "notice", "coated"]
    for number in range(20):
        meta = DocumentMeta(
            doc_id=f"BULK-{number}",
            title=f"Bulk document {number}",
            doc_type=DocType.CONTRACT,
            access_roles=frozenset({"buyer"}),
            source_uri=f"bulk-{number}",
            content_hash=str(number),
        )
        chunks = [
            Chunk(
                chunk_id=f"BULK-{number}#{i}",
                position=i,
                heading="",
                text=f"PRT-{number:02}{i:03}-A " + " ".join(rng.choices(words, k=40)),
                meta=meta,
            )
            for i in range(500)
        ]
        vectors = [[rng.gauss(0, 0.06) for _ in range(256)] for _ in chunks]
        stored = StoredDocument(meta=meta, declared=meta, signature=(), text_hashes=())
        await index.put("large", stored, chunks, vectors, model_id="hash-trigram-256")
    caller = Principal(principal_id="b", tenant_id="large", role="buyer")
    await library.retriever.search(caller, "warm up")

    async def round_() -> float:
        taken = []
        for i in range(40):
            started = time.perf_counter()
            found = await library.retriever.search(caller, f"price tolerance PRT-07{i:03}-A")
            taken.append(time.perf_counter() - started)
            assert found[0].chunk.chunk_id == f"BULK-7#{i}"
        return p95(taken)

    # The promise is 200 ms. PostgreSQL keeps it with little to spare for a question like
    # this one, whose words are in every chunk, and a shared CI machine is slower than a
    # laptop. So there the limit only catches a change that makes it much worse.
    limit = 0.200 if isinstance(index, LocalIndex) else 0.400
    assert await quickest(round_, below=limit) < limit


async def test_both_indexes_score_words_alike(index: SearchIndex, library: Library) -> None:
    """The formula is written down twice, once in Python and once in SQL."""
    if isinstance(index, LocalIndex):
        pytest.skip("this one is what the other is compared with")
    local = LocalIndex()
    await Library(local).load()
    for who in (BUYER, MANAGER, VIEWER):
        permit = Permit.of(who, FakeClock().now().date())
        for question in QUESTIONS:
            words = tokenise(question["ask"])
            expected = await local.sparse(who.tenant_id, words, permit, 50)
            found = await index.sparse(who.tenant_id, words, permit, 50)
            assert [c for c, _ in found] == [c for c, _ in expected]
            assert [s for _, s in found] == pytest.approx([s for _, s in expected], rel=1e-12)


# --- Permission --------------------------------------------------------------------


@pytest.mark.parametrize("who", [BUYER, CLERK, VIEWER, STRANGER], ids=lambda p: p.principal_id)
@pytest.mark.parametrize("mode", ["hybrid", "dense", "sparse"])
async def test_a_restricted_chunk_never_reaches_a_role_that_may_not_read_it(
    library: Library, who: Principal, mode: Mode
) -> None:
    for ask in ("walk-away price for WDG-003-A", "Target margin note", "management only"):
        assert RESTRICTED not in await library.documents(ask, who=who, k=50, mode=mode)


async def test_the_role_that_may_read_it_finds_it(library: Library) -> None:
    assert (await library.documents("walk-away price", who=MANAGER))[0] == RESTRICTED


async def test_a_hidden_document_does_not_move_the_ranking(index: SearchIndex) -> None:
    """Rarity counted over everything would tell a caller that something is there."""
    library = Library(index)
    await library.load()
    before = await library.retriever.search(BUYER, "walk-away price for housings", k=20)
    await library.pipeline.withdraw("demo", RESTRICTED)
    after = await library.retriever.search(BUYER, "walk-away price for housings", k=20)
    assert [(f.chunk.chunk_id, f.score) for f in before] == [
        (f.chunk.chunk_id, f.score) for f in after
    ]


async def test_another_tenant_has_nowhere_to_look(library: Library) -> None:
    assert await library.documents("price protection", who=STRANGER, k=50) == []
    assert await library.index.documents("other") == {}


async def test_the_same_document_in_two_tenants_is_two_documents(library: Library) -> None:
    await library.load("other")
    await library.pipeline.withdraw("demo", "CTR-2001")
    assert "CTR-2001" in await library.documents("price protection CTR-2001", who=STRANGER)
    assert "CTR-2001" not in await library.documents("price protection CTR-2001")


async def test_a_caller_limited_to_a_supplier_sees_only_its_documents(library: Library) -> None:
    limited = BUYER.model_copy(update={"supplier_ids": frozenset({"SUP-2002"})})
    assert await library.documents("price protection and goods-in rules", who=limited, k=50) == [
        "CTR-2002"
    ]


@pytest.mark.parametrize("tenant", ["", "Demo", 'x"; DROP TABLE a; --', "a_b", "../x"])
async def test_a_tenant_name_that_could_be_sql_is_refused(index: SearchIndex, tenant: str) -> None:
    with pytest.raises(ValueError, match="unsafe tenant id"):
        await index.documents(tenant)


# --- Time --------------------------------------------------------------------------


async def test_a_replaced_price_list_is_not_current(library: Library) -> None:
    found = await library.documents("price list WDG-003-A unit price", k=50)
    assert "PL-2001-2026" in found
    assert "PL-2001-2025" not in found


async def test_the_old_price_list_is_current_until_the_new_one_starts(index: SearchIndex) -> None:
    library = Library(index, datetime(2025, 6, 10, tzinfo=UTC))
    await library.load()
    found = await library.documents("price list WDG-003-A unit price", k=50)
    assert "PL-2001-2025" in found
    assert "PL-2001-2026" not in found


async def test_an_expired_contract_is_not_an_answer(library: Library) -> None:
    assert "CTR-1999" not in await library.documents("CTR-1999 price protection", k=50)


async def test_a_contract_and_its_amendment_are_both_found_and_marked(library: Library) -> None:
    found = await library.retriever.search(BUYER, "price protection CTR-2001", k=10)
    by_document = {f.chunk.meta.doc_id: f.chunk.meta for f in found}
    assert by_document["CTR-2001"].superseded_by == "CTR-2001-A1"
    assert by_document["CTR-2001-A1"].supersedes == "CTR-2001"
    assert by_document["CTR-2002"].superseded_by is None


# --- Mechanics ---------------------------------------------------------------------


def test_part_numbers_survive_tokenising_whole() -> None:
    one, two = set(tokenise("WDG-003-A")), set(tokenise("WDG-003-B"))
    assert "wdg-003-a" in one
    assert "wdg-003-a" not in two
    assert {"wdg", "003"} <= one & two
    assert identifiers("the price of WDG-003-A on 2026-01-01, walk-away") == {"wdg-003-a"}


def test_fusion_uses_rank_and_not_score() -> None:
    dense = [("a", 0.99), ("b", 0.98)]
    sparse = [("b", 41.0), ("c", 3.0)]
    fused = fuse([(dense, 1.0), (sparse, 1.0)])
    assert [c for c, _ in fused] == ["b", "a", "c"]
    assert fused[0][1] == pytest.approx(1 / 62 + 1 / 61)


async def test_vectors_from_two_models_are_never_mixed(library: Library) -> None:
    other = CachedEmbedder(HashEmbedder(64), library.db)
    with pytest.raises(IndexStale):
        await Retriever(library.index, other, clock=FakeClock()).search(BUYER, "price")
    pipeline = IngestionPipeline(library.index, other)
    report = await pipeline.sync("demo", load_folder(CORPUS), rebuild=True)
    assert report.updated
    assert await Retriever(library.index, other, clock=FakeClock()).search(BUYER, "price")


async def test_the_index_survives_a_restart(tmp_path: Path) -> None:
    path = tmp_path / "foreman.db"
    await Library(LocalIndex(Database(path))).load()
    again = Library(LocalIndex(Database(path)))
    assert "CTR-2002" in await again.documents("CST-400-A")


async def test_two_processes_see_each_others_changes(tmp_path: Path) -> None:
    path = tmp_path / "foreman.db"
    one, two = (Library(LocalIndex(Database(path))) for _ in range(2))
    await one.load()
    assert await two.documents("CST-400-A") != []
    await one.pipeline.withdraw("demo", "CTR-2002")
    assert "CTR-2002" not in await two.documents("CST-400-A")


async def test_search_works_without_numpy(monkeypatch: pytest.MonkeyPatch) -> None:
    with_numpy = Library(LocalIndex())
    await with_numpy.load()
    expected = await with_numpy.documents("delivery notice")
    monkeypatch.setattr(index_module, "np", None)
    without = Library(LocalIndex())
    await without.load()
    assert await without.documents("delivery notice") == expected


# --- Answers -----------------------------------------------------------------------


def _says(*answers: str) -> MockProvider:
    left = list(answers)

    def script(messages: list[Message], tools: list[ToolSchema], options: CallOptions) -> Turn:
        return Turn(content=left.pop(0))

    return MockProvider({StepKind.ANSWER: script})


async def test_an_answer_cites_what_it_says(library: Library) -> None:
    generator = Generator(library.retriever, MockProvider(competent_model()))
    answer = await generator.answer(BUYER, "What price protection applies to a confirmed price?")
    assert not answer.abstained
    assert answer.groundedness == 1.0
    retrieved = {p.citation for p in answer.passages}
    assert all(set(s.citations) <= retrieved and s.citations for s in answer.statements)


async def test_a_contract_and_its_amendment_are_shown_as_a_conflict(library: Library) -> None:
    generator = Generator(library.retriever, MockProvider(competent_model()))
    answer = await generator.answer(
        BUYER, "What price protection applies under CTR-2001?", supplier_id="SUP-2001"
    )
    (conflict,) = [c for c in answer.conflicts if "CTR-2001-A1" in c.later]
    assert conflict.earlier_date == "2025-06-01"
    assert conflict.later_date == "2026-03-01"
    assert any("3" in n for n in conflict.only_earlier)
    assert any("5" in n for n in conflict.only_later)


async def test_two_suppliers_with_different_terms_are_not_a_conflict(library: Library) -> None:
    found = await library.retriever.search(BUYER, "price protection", k=20)
    pairs = find_conflicts([as_passage(f) for f in found])
    assert all("CTR-2002" not in c.earlier + c.later for c in pairs)


async def test_a_question_the_documents_do_not_answer_gets_no_answer(library: Library) -> None:
    generator = Generator(library.retriever, MockProvider(competent_model()))
    answer = await generator.answer(BUYER, "Who won the regatta yesterday evening?")
    assert answer.abstained
    assert answer.text == ABSTAINED


async def test_with_nothing_retrieved_the_model_is_not_asked(library: Library) -> None:
    model = _says()
    answer = await Generator(library.retriever, model).answer(STRANGER, "price protection?")
    assert answer.abstained


async def test_an_invented_figure_is_sent_back_and_then_dropped(library: Library) -> None:
    good = "A confirmed price may exceed the ordered price by up to 5% [CTR-2001-A1#2]."
    bad = "The supplier may add 40% [CTR-2001-A1#2]."
    model = _says(f"{good} {bad}", f"{good} {bad}")
    answer = await Generator(library.retriever, model).answer(
        BUYER, "price protection CTR-2001", supplier_id="SUP-2001"
    )
    assert [s.text for s in answer.unsupported] == [bad]
    assert answer.text == good


async def test_an_answer_that_is_corrected_is_accepted(library: Library) -> None:
    good = "A confirmed price may exceed the ordered price by up to 5% [CTR-2001-A1#2]."
    answer = await Generator(library.retriever, _says("It is 5%.", good)).answer(
        BUYER, "price protection CTR-2001", supplier_id="SUP-2001"
    )
    assert answer.text == good
    assert not answer.unsupported


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("The limit is 3% [A#1].", ""),
        ("The limit is 3%. [A#1]", ""),
        ("The limit is 3%.", "no citation"),
        ("The limit is 3% [B#9].", "cites [B#9], which was not retrieved"),
        ("The limit is 4% [A#1].", "4% is not in the passage"),
    ],
)
def test_each_way_a_statement_can_fail(text: str, problem: str) -> None:
    passage = Passage(citation="[A#1]", title="A", text="The limit is 3%.", effective_date=None)
    (statement,) = check(text, [passage])
    assert statement.problem == problem


def test_the_questions_name_only_documents_the_corpus_has() -> None:
    documents = {Path(d.uri).stem for d in load_folder(CORPUS)}
    assert {e for q in QUESTIONS for e in q["expect"]} <= documents
