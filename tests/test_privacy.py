"""Forgetting, tested as a code path. A policy document has never deleted anything."""

from __future__ import annotations

import time
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import SecretStr

from foreman.bootstrap import Paths
from foreman.models.agent_state import HumanDecision
from foreman.models.labels import Label, LabelSource
from foreman.obs.tracing import JsonlSink
from foreman.scenarios import SCENARIOS, all_worlds
from foreman.security.privacy import (
    ErasureService,
    KnownNames,
    Redactor,
    detect_pii,
    redact,
)
from foreman.utils.text import mentions
from tests.support import BUYER, Ran, run_scenario

SUPPLIER = "SUP-1002"
ORDER = "PO-1002"


@pytest.fixture
async def ran(tmp_path: Path) -> Ran:
    """A run that has left something in every store there is."""
    pytest.importorskip("duckdb")
    from foreman.obs.warehouse import Warehouse

    paths = Paths.under(tmp_path)
    paths.warehouse.mkdir()
    ran = await run_scenario("price-variance", paths=paths)
    await ran.app.decide(ran.handle.run_id, HumanDecision(verdict="approve", reviewer=BUYER))
    await ran.app.graph.rebuild(BUYER.tenant_id)
    store = Warehouse(paths.warehouse)
    store.ingest_traces(JsonlSink(paths.traces))
    store.ingest_labels(await ran.app.labels.all())
    store.rebuild()
    return ran


def files_mentioning(folder: Path, wanted: str) -> Iterator[str]:
    for path in folder.rglob("*"):
        if path.is_file() and mentions(path.read_bytes().decode("utf-8", "ignore"), wanted):
            yield path.name


async def test_erasure_reaches_every_store(ran: Ran, tmp_path: Path) -> None:
    stores = set(ran.app.erasure.store_names)
    assert stores >= {"run_history", "review_queue", "episodic", "labels", "traces"}
    assert {"documents", "graph", "warehouse"} <= stores
    before = {s.name for s in ran.app.erasure._stores if await s.mentions_entity("demo", SUPPLIER)}
    assert before >= {"run_history", "episodic", "traces", "documents", "graph", "warehouse"}

    report = await ran.app.forget("demo", SUPPLIER, by="cli:manager")
    assert (report.complete, report.remaining) == (True, [])
    for store in ran.app.erasure._stores:
        assert not await store.mentions_entity("demo", SUPPLIER), store.name
    # Not only by asking the stores: the files themselves, apart from the audit chain
    # and the ERP's own ledger, which is another system's record.
    assert set(files_mentioning(tmp_path / "traces", SUPPLIER)) == set()
    assert set(files_mentioning(tmp_path / "warehouse", SUPPLIER)) == set()
    assert "SUP-1002" not in (tmp_path / "audit.jsonl").read_text()


async def test_what_belongs_to_a_suppliers_runs_goes_too(tmp_path: Path) -> None:
    """A review, a label and a notice name the order and the run, and never the supplier."""
    hook = ("https://hooks.example.test/in", SecretStr("not-a-real-secret-only-for-a-test"))
    where = Paths.under(tmp_path)
    ran = await run_scenario("price-variance", world=all_worlds(), paths=where, webhook=hook)
    # The price of another supplier's order is a question for a person too.
    kept = await run_scenario("over-ceiling", app=ran.app)
    app, run_id = ran.app, ran.handle.run_id
    for one in (run_id, kept.handle.run_id):
        await app.labels.add([_checked(one)])

    def rows(table: str) -> list[str]:
        return [str(row) for row in app.database.query(f"SELECT * FROM {table}")]

    tables = ("reviews", "labels", "notices", "runs", "run_events")
    for table in tables:
        for one in (run_id, kept.handle.run_id):
            assert any(one in row for row in rows(table)), table
    report = await app.forget("demo", SUPPLIER, by="cli:manager")
    assert report.complete
    assert min(report.removed[n] for n in ("review_queue", "labels", "notices")) >= 1
    for table in tables:
        assert not any(run_id in row or ORDER in row for row in rows(table)), table
        assert any(kept.handle.run_id in row for row in rows(table)), table


def _checked(run_id: str) -> Label:
    return Label(
        tenant_id="demo",
        run_id=run_id,
        line_id="L1",
        source=LabelSource.AUDIT,
        needs_human=True,
        at=datetime(2026, 6, 1, tzinfo=UTC),
    )


async def test_a_store_that_only_knows_the_run_is_asked_about_it() -> None:
    class Forgetful:
        name = "copies"

        async def erase_entity(self, tenant_id: str, entity_id: str) -> int:
            return 0

        async def mentions_entity(self, tenant_id: str, entity_id: str) -> bool:
            return False

        async def erase_runs(self, tenant_id: str, run_ids: Sequence[str]) -> int:
            return 0

        async def holds_runs(self, tenant_id: str, run_ids: Sequence[str]) -> bool:
            return "run_1" in run_ids

        async def expire(self, tenant_id: str, before: object) -> int:
            return 0

    class Finder:
        async def runs_mentioning(self, tenant_id: str, entity_id: str) -> list[str]:
            return ["run_1"]

    report = await ErasureService([Forgetful()], Finder()).erase("demo", "x")
    assert (report.complete, report.remaining) == (False, ["copies"])


async def test_a_store_that_still_remembers_is_reported() -> None:
    class Stubborn:
        name = "old_backup"

        async def erase_entity(self, tenant_id: str, entity_id: str) -> int:
            return 1

        async def mentions_entity(self, tenant_id: str, entity_id: str) -> bool:
            return True

        async def expire(self, tenant_id: str, before: object) -> int:
            return 0

    report = await ErasureService([Stubborn()]).erase("demo", "x")
    assert (report.complete, report.remaining) == (False, ["old_backup"])


async def test_an_erased_document_does_not_come_back(ran: Ran) -> None:
    """The source file is not ours to delete, so the index has to remember to leave it out."""
    question = "What price increase is allowed?"
    await ran.app.answer(BUYER, question)
    await ran.app.forget("demo", SUPPLIER, by="t")
    await ran.app.library.refresh("demo")
    assert not await ran.app.library.mentions_entity("demo", SUPPLIER)


async def test_old_records_expire_and_waiting_work_does_not() -> None:
    ran = await run_scenario("price-variance")
    later = ran.app.deps.clock.now() + timedelta(days=400)
    await ran.app.erasure.expire("demo", later)
    # Someone still has to decide this one, however old it is.
    assert len(await ran.app.deps.store.runs("demo")) == 1
    await ran.app.decide(ran.handle.run_id, HumanDecision(verdict="reject", reviewer=BUYER))
    await ran.app.erasure.expire("demo", later)
    assert await ran.app.deps.store.runs("demo") == []


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("mail a.person@example.com today", "email"),
        ("call +44 20 7946 0958", "phone"),
        ("call 020 7946 0958", "phone"),
        ("Attn: Jordan Example", "name"),
        ("pay to GB29 NWBK 6016 1331 9268 19", "iban"),
    ],
)
def test_personal_data_is_found_and_replaced_by_its_kind(text: str, kind: str) -> None:
    assert [m.kind for m in detect_pii(text)] == [kind]
    assert f"[{kind}]" in redact(text)


@pytest.mark.parametrize("text", ["PO-1001", "4500012345", "WDG-003-A at 12.50", "2026-06-12"])
def test_numbers_that_matter_are_not_mistaken_for_people(text: str) -> None:
    assert redact(text) == text


@pytest.mark.parametrize(
    ("name", "text", "hidden"),
    [
        ("Ana O'Neil", "ask ANA O'NEIL today", "ask [name] today"),
        ("Jo", "Jo, Joan and Jo.", "[name], Joan and [name]."),
        ("Sam Example Jr.", "Signed, Sam Example Jr.", "Signed, [name]"),
        ("  Lee Sample  ", "Lee Sample/Lee Samples", "[name]/Lee Samples"),
        ("\u0130pek Example", "ipek example", "[name]"),
        ("???", "???", "???"),
    ],
)
def test_known_names_are_found_whole_and_in_any_case(name: str, text: str, hidden: str) -> None:
    assert redact(text, [name]) == hidden


def test_two_names_that_start_alike_are_both_hidden() -> None:
    names = KnownNames(["Sam Example", "Sam Example Baker"])
    assert redact("Sam Example Baker met Sam Example", names) == "[name] met [name]"


def test_the_number_of_known_names_does_not_slow_a_line_down() -> None:
    """Found under load: every name was tried on every text, which took most of the time."""
    line = "PO-1001 L1 confirmed 100 at 12.50, asked Person 7 Example about the rest. " * 5

    def seconds(count: int) -> float:
        names = KnownNames(f"Contact{i} Example" for i in range(count))
        began = time.perf_counter()
        for _ in range(200):
            detect_pii(line, names)
        return time.perf_counter() - began

    few = min(seconds(1) for _ in range(3))
    assert min(seconds(20_000) for _ in range(3)) < few * 5


def test_a_name_is_known_from_the_crm_and_hidden_by_field() -> None:
    redactor = Redactor(known_names=["Jordan Example"])
    assert redactor.text("Spoke to jordan example.") == "Spoke to [name]."
    assert redactor.value({"contact_name": "Anyone", "qty": 3}) == {
        "contact_name": "[contact_name]",
        "qty": 3,
    }


@pytest.mark.parametrize("name", SCENARIOS)
async def test_no_contact_is_left_in_any_record_of_a_run(name: str) -> None:
    ran = await run_scenario(name)
    kept = ran.state.model_dump_json()
    kept += "".join(s.model_dump_json() for s in ran.app.spans("demo", ran.handle.run_id))
    kept += "".join(e.model_dump_json() for e in await ran.app.deps.store.events(ran.handle.run_id))
    for contact in SCENARIOS[name].world().contacts.values():
        for detail in (contact.name, contact.email, contact.phone):
            assert detail not in kept
