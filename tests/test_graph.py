"""Questions that no passage answers. Which orders does a late part reach?"""

from __future__ import annotations

import os
import re
from collections.abc import AsyncIterator
from datetime import date
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from foreman.core.errors import TransientError
from foreman.ingestion.pipeline import IngestionPipeline, load_folder
from foreman.models.knowledge import SourceDocument
from foreman.models.procurement import BillLine, ProductionOrder, PurchaseOrder, Shipment
from foreman.providers.base import CallOptions, Message, StepKind, ToolSchema
from foreman.providers.mock import HashEmbedder, MockProvider, Turn
from foreman.rag.embeddings import CachedEmbedder
from foreman.rag.graph.build import DocumentEdges, GraphImpact
from foreman.rag.graph.queries import DELAY, WITHDRAWAL, between, communities, neighbourhood, reach
from foreman.rag.graph.store import (
    Edge,
    EdgeKind,
    GraphStore,
    MemoryGraph,
    Neo4jGraph,
    Node,
    NodeKind,
)
from foreman.rag.index import LocalIndex
from foreman.utils.clock import FakeClock
from tests.support import run_scenario

CORPUS = Path(__file__).parent / "corpus"


def part(key: str) -> Node:
    return Node(NodeKind.PART, key)


def assembly(key: str) -> Node:
    return Node(NodeKind.ASSEMBLY, key)


def link(start: Node, kind: EdgeKind, end: Node, **more: Any) -> Edge:
    return Edge(start=start, kind=kind, end=end, source=more.pop("source", "erp"), **more)


# --- A driver that understands the four queries the store sends ------------------------


class FakeDriver:
    """Neo4j's side of the conversation, kept in a list. It checks what it is sent."""

    def __init__(self) -> None:
        self.edges: list[dict[str, Any]] = []
        self.queries: list[str] = []

    async def execute_query(self, query: str, parameters_: dict[str, Any]) -> Any:
        self.queries.append(query)
        rows: list[dict[str, Any]] = []
        tenant = re.search(r":(T_\w+)", query)
        assert tenant, "every query names a tenant"
        label = tenant.group(1)
        if query.startswith("UNWIND"):
            found = re.search(r"\(a:\w+:(\w+) .*\(b:\w+:(\w+) .*\[r:(\w+) ", query)
            assert found
            start, end, kind = found.groups()
            for row in parameters_["rows"]:
                record = {
                    "al": [label, start],
                    "a": row["a"],
                    "kind": kind,
                    "bl": [end, label],
                    "b": row["b"],
                    "source": row["source"],
                    "confidence": row["confidence"],
                    "slack": row["slack"],
                }
                keys = ("al", "a", "kind", "bl", "b", "source")
                self.edges = [e for e in self.edges if any(e[k] != record[k] for k in keys)]
                self.edges.append(record)
        elif "DELETE r" in query:
            source = parameters_["source"]
            keep = [e for e in self.edges if e["source"] != source or label not in e["al"]]
            rows = [{"n": len(self.edges) - len(keep)}]
            self.edges = keep
        elif "RETURN labels(a)" in query:
            side = "b" if "labels(b) AND" in query else "a"
            nodes, kinds = parameters_["nodes"], parameters_["kinds"]
            rows = [
                e
                for e in self.edges
                if label in e["al"]
                and (kinds is None or e["kind"] in kinds)
                and (nodes is None or any(n[0] in e[f"{side}l"] and n[1] == e[side] for n in nodes))
            ]
        return [_Record(r) for r in rows], None, None

    async def close(self) -> None: ...


class _Record(dict[str, Any]):
    def data(self) -> dict[str, Any]:
        return dict(self)


@pytest.fixture(params=["memory", "stand-in", "neo4j"])
async def store(request: pytest.FixtureRequest) -> AsyncIterator[GraphStore]:
    if request.param == "memory":
        yield MemoryGraph()
        return
    if request.param == "stand-in":
        yield Neo4jGraph(FakeDriver())
        return
    url = os.environ.get("FOREMAN_TEST_NEO4J_URL")
    if not url:
        pytest.skip("FOREMAN_TEST_NEO4J_URL is not set")
    neo4j = pytest.importorskip("neo4j")
    # The database is the test's own and asks for no password, so any will do.
    async with neo4j.AsyncGraphDatabase.driver(url, auth=("neo4j", "unused")) as db:
        for tenant in ("demo", "other"):
            await db.execute_query(f"MATCH (n:T_{tenant}) DETACH DELETE n")
    graph = Neo4jGraph.connect(url, "neo4j", SecretStr("unused"))
    yield graph
    await graph.close()


async def _plant(store: GraphStore) -> None:
    await store.put(
        "demo",
        [
            link(part("P-1"), EdgeKind.COMPONENT_OF, assembly("A-1")),
            link(assembly("A-1"), EdgeKind.COMPONENT_OF, assembly("A-2")),
            link(assembly("A-2"), EdgeKind.ORDERED_IN, Node(NodeKind.PURCHASE_ORDER, "PO-9")),
            link(part("P-2"), EdgeKind.COMPONENT_OF, assembly("A-2")),
            link(Node(NodeKind.SUPPLIER, "S-1"), EdgeKind.SUPPLIES, part("P-1")),
        ],
    )


# --- Traversal -----------------------------------------------------------------------------


async def test_a_two_hop_impact_question_is_answered(store: GraphStore) -> None:
    await _plant(store)
    routes = await reach(store, "demo", part("P-1"), WITHDRAWAL)
    assert [str(r.end) for r in routes] == ["Assembly A-1", "Assembly A-2", "PurchaseOrder PO-9"]
    assert str(routes[1]) == ("Part P-1 -component_of-> Assembly A-1 -component_of-> Assembly A-2")


async def test_a_loop_in_the_bill_of_materials_ends(store: GraphStore) -> None:
    await _plant(store)
    await store.put("demo", [link(assembly("A-2"), EdgeKind.COMPONENT_OF, assembly("A-1"))])
    routes = await reach(store, "demo", part("P-1"), DELAY)
    assert [r.end.key for r in routes] == ["A-1", "A-2"]


async def test_depth_is_capped(store: GraphStore) -> None:
    chain = [assembly(f"A-{i}") for i in range(12)]
    await store.put(
        "demo",
        [link(a, EdgeKind.COMPONENT_OF, b) for a, b in pairwise(chain)],
    )
    assert len(await reach(store, "demo", chain[0], DELAY)) == 6
    assert len(await reach(store, "demo", chain[0], DELAY, max_depth=2)) == 2


async def test_a_path_crosses_edges_in_both_directions(store: GraphStore) -> None:
    await _plant(store)
    chain = await between(store, "demo", Node(NodeKind.SUPPLIER, "S-1"), part("P-2"))
    assert chain is not None
    assert [e.kind for e in chain] == [
        EdgeKind.SUPPLIES,
        EdgeKind.COMPONENT_OF,
        EdgeKind.COMPONENT_OF,
        EdgeKind.COMPONENT_OF,
    ]
    assert await between(store, "demo", part("P-1"), part("NOWHERE")) is None


async def test_a_neighbourhood_is_both_directions_and_no_further(store: GraphStore) -> None:
    await _plant(store)
    edges = await neighbourhood(store, "demo", part("P-1"), hops=1)
    one = {str(n) for e in edges for n in (e.start, e.end)}
    assert one == {"Part P-1", "Supplier S-1", "Assembly A-1"}


async def test_tenants_do_not_share_a_graph(store: GraphStore) -> None:
    await _plant(store)
    assert await store.edges("other") == []
    assert await reach(store, "other", part("P-1"), DELAY) == []


async def test_a_source_is_forgotten_as_a_whole(store: GraphStore) -> None:
    await _plant(store)
    await store.put("demo", [link(part("P-9"), EdgeKind.SUBSTITUTE_FOR, part("P-1"), source="DOC")])
    assert await store.drop("demo", "DOC") == 1
    assert all(e.source == "erp" for e in await store.edges("demo"))


async def test_the_same_edge_twice_is_one_edge(store: GraphStore) -> None:
    await _plant(store)
    await _plant(store)
    assert len(await store.edges("demo")) == 5


async def test_communities_are_stable_and_described_by_counting(store: GraphStore) -> None:
    await _plant(store)
    await store.put("demo", [link(Node(NodeKind.SUPPLIER, "S-9"), EdgeKind.SUPPLIES, part("P-9"))])
    first = await communities(store, "demo")
    assert first == await communities(store, "demo")
    assert sum(len(c.members) for c in first) == 8
    (alone,) = [c for c in first if part("P-9") in c.members]
    assert alone.members == (part("P-9"), Node(NodeKind.SUPPLIER, "S-9"))
    assert alone.summary.startswith("2 linked records (1 Part, 1 Supplier)")
    assert "Suppliers: S-9." in alone.summary


@pytest.mark.parametrize("tenant", ["", "a b", "x) DETACH DELETE (n", "a_b"])
async def test_a_tenant_name_that_could_be_cypher_is_refused(tenant: str) -> None:
    driver = FakeDriver()
    with pytest.raises(ValueError, match="unsafe tenant id"):
        await Neo4jGraph(driver).edges(tenant)
    assert driver.queries == []


async def test_values_travel_as_parameters_and_never_in_the_query() -> None:
    driver = FakeDriver()
    graph = Neo4jGraph(driver)
    await graph.put("demo", [link(part("x'}) DELETE (n"), EdgeKind.ORDERED_IN, part("y"))])
    await graph.edges("demo", [part("x'}) DELETE (n")])
    await graph.drop("demo", "'; bad")
    assert not any("x'}" in q or "bad" in q for q in driver.queries)


# --- Impact ------------------------------------------------------------------------------------


class Source:
    """The systems of record, small enough to read."""

    def __init__(self) -> None:
        self.reads = 0
        self.down = False

    async def purchase_orders(self) -> list[PurchaseOrder]:
        self.reads += 1
        if self.down:
            raise TransientError("the ERP is not answering")
        return []

    async def shipments_for(self, po_number: str) -> list[Shipment]:
        return []

    async def bill_of_materials(self) -> list[BillLine]:
        return [
            BillLine(assembly="A-1", component="P-1"),
            BillLine(assembly="A-2", component="A-1"),
        ]

    async def production_orders(self) -> list[ProductionOrder]:
        def build(number: str, made: str, slack: int) -> ProductionOrder:
            return ProductionOrder(
                order_no=number,
                assembly=made,
                starts_on=date(2026, 6, 15),
                slack_days=slack,
                site="Plant 01",
            )

        return [build("MO-1", "A-1", 0), build("MO-2", "A-2", 21)]


async def test_a_slip_within_an_orders_slack_does_not_reach_it() -> None:
    impact = GraphImpact(MemoryGraph(), Source(), clock=FakeClock())
    short = await impact.impact("demo", "P-1", slip_days=14)
    assert "ProductionOrder MO-1" in short.affected
    assert "ProductionOrder MO-2" not in short.affected
    long = await impact.impact("demo", "P-1", slip_days=30)
    assert "ProductionOrder MO-2" in long.affected


async def test_the_graph_is_built_once_and_refreshed_when_old() -> None:
    source, clock = Source(), FakeClock()
    impact = GraphImpact(MemoryGraph(), source, clock=clock)
    await impact.impact("demo", "P-1")
    await impact.impact("demo", "P-1")
    assert source.reads == 1
    clock.advance(3601)
    source.down = True
    assert (await impact.impact("demo", "P-1")).affected  # Old, and better than nothing.
    with pytest.raises(TransientError):
        await impact.impact("other", "P-1")  # Never built, so there is nothing to fall back on.


async def test_the_date_slip_scenario_names_what_it_delays() -> None:
    ran = await run_scenario("date-slip")
    assert "assess_impact" in ran.called
    said = ran.state.model_dump_json()
    assert "MO-5001" in said


# --- What documents say --------------------------------------------------------------------------


def _reader(replies: str) -> MockProvider:
    def script(messages: list[Message], tools: list[ToolSchema], options: CallOptions) -> Turn:
        text = messages[-1].content
        return Turn(content=replies if "may be used in place of" in text else '{"substitutes": []}')

    return MockProvider({StepKind.EXTRACT: script})


async def _ingest(graph: GraphStore, model: MockProvider, *drop: str) -> IngestionPipeline:
    pipeline = IngestionPipeline(
        LocalIndex(), CachedEmbedder(HashEmbedder()), listeners=[DocumentEdges(graph, model)]
    )
    documents: list[SourceDocument] = [d for d in load_folder(CORPUS) if d.uri not in drop]
    await pipeline.sync("demo", documents)
    return pipeline


SAYS = (
    '{"substitutes": [{"part": "WDG-003-A", "may_be_replaced_by": "WDG-003-B", "quote": '
    '"WDG-003-B may be used in place of WDG-003-A in every assembly.", "confidence": 0.99}]}'
)


async def test_a_suggested_edge_says_it_is_unconfirmed() -> None:
    graph = MemoryGraph()
    await _ingest(graph, _reader(SAYS))
    (route,) = await reach(graph, "demo", part("WDG-003-B"), [EdgeKind.SUBSTITUTE_FOR])
    assert route.end == part("WDG-003-A")
    assert route.confidence == 0.7  # Whatever confidence the model claimed.
    assert "unconfirmed 70%" in str(route)


async def test_a_suggestion_the_text_does_not_contain_is_dropped() -> None:
    graph = MemoryGraph()
    await _ingest(graph, _reader(SAYS.replace("every assembly", "no assembly")))
    assert await graph.edges("demo", kinds=[EdgeKind.SUBSTITUTE_FOR]) == []


async def test_withdrawing_a_document_takes_its_edges_with_it() -> None:
    graph = MemoryGraph()
    pipeline = await _ingest(graph, _reader(SAYS))
    amends = await graph.edges("demo", kinds=[EdgeKind.AMENDS])
    assert [str(e.end) for e in amends] == ["Contract CTR-2001"]
    await pipeline.withdraw("demo", "CTR-2001-A1")
    await pipeline.withdraw("demo", "SPEC-WDG-003-B")
    assert await graph.edges("demo", kinds=[EdgeKind.AMENDS, EdgeKind.SUBSTITUTE_FOR]) == []
