"""Nodes, edges and where they are kept. One namespace per tenant here too.

A store answers one question: which edges leave these nodes. The traversals are
written once on top of that, so memory and Neo4j cannot disagree about a cycle.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from enum import StrEnum
from typing import Any, NamedTuple, Protocol

from pydantic import BaseModel, ConfigDict, Field, SecretStr

__all__ = ["Edge", "EdgeKind", "GraphStore", "MemoryGraph", "Neo4jGraph", "Node", "NodeKind"]


class NodeKind(StrEnum):
    SUPPLIER = "Supplier"
    PART = "Part"
    ASSEMBLY = "Assembly"
    PURCHASE_ORDER = "PurchaseOrder"
    PRODUCTION_ORDER = "ProductionOrder"
    CONTRACT = "Contract"
    AMENDMENT = "Amendment"
    SHIPMENT = "Shipment"
    SITE = "Site"


class EdgeKind(StrEnum):
    SUPPLIES = "supplies"
    COMPONENT_OF = "component_of"
    SUBSTITUTE_FOR = "substitute_for"
    GOVERNED_BY = "governed_by"
    AMENDS = "amends"
    ORDERED_IN = "ordered_in"
    BUILT_IN = "built_in"
    SCHEDULED_FOR = "scheduled_for"
    DELIVERS_TO = "delivers_to"


class Node(NamedTuple):
    kind: NodeKind
    key: str

    def __str__(self) -> str:
        return f"{self.kind} {self.key}"


class Edge(BaseModel):
    model_config = ConfigDict(frozen=True)

    start: Node
    kind: EdgeKind
    end: Node
    #: What stated it: a connector's name, or a document's ID. Removed together.
    source: str
    #: 1 for a fact from a system of record. Less for something read out of a text.
    confidence: float = Field(default=1.0, gt=0, le=1)
    #: Days this link can absorb before the delay reaches the far end.
    slack_days: int = Field(default=0, ge=0)


class GraphStore(Protocol):
    async def put(self, tenant_id: str, edges: Iterable[Edge]) -> None: ...

    async def drop(self, tenant_id: str, source: str) -> int:
        """Forget everything one source said."""
        ...

    async def edges(
        self,
        tenant_id: str,
        nodes: Sequence[Node] | None = None,
        *,
        kinds: Sequence[EdgeKind] | None = None,
        inbound: bool = False,
    ) -> list[Edge]:
        """Edges leaving these nodes, or arriving at them, or all of them."""
        ...


def _ordered(edges: Iterable[Edge]) -> list[Edge]:
    return sorted(edges, key=lambda e: (e.start, e.kind, e.end, e.source))


class MemoryGraph:
    """The default. Rebuilt from the connectors and the documents whenever it is needed."""

    def __init__(self) -> None:
        self._edges: dict[str, dict[tuple[Node, EdgeKind, Node, str], Edge]] = {}

    async def put(self, tenant_id: str, edges: Iterable[Edge]) -> None:
        held = self._edges.setdefault(tenant_id, {})
        held.update({(e.start, e.kind, e.end, e.source): e for e in edges})

    async def drop(self, tenant_id: str, source: str) -> int:
        held = self._edges.get(tenant_id, {})
        gone = [key for key, edge in held.items() if edge.source == source]
        for key in gone:
            del held[key]
        return len(gone)

    async def edges(
        self,
        tenant_id: str,
        nodes: Sequence[Node] | None = None,
        *,
        kinds: Sequence[EdgeKind] | None = None,
        inbound: bool = False,
    ) -> list[Edge]:
        wanted = None if nodes is None else set(nodes)
        return _ordered(
            e
            for e in self._edges.get(tenant_id, {}).values()
            if (kinds is None or e.kind in kinds)
            and (wanted is None or (e.end if inbound else e.start) in wanted)
        )


class Neo4jGraph:
    """The same graph in Neo4j. The community edition has one database, so a tenant is a label.

    Labels and relationship types cannot be parameters in Cypher. The tenant is checked
    against a pattern, the rest are enums, and every value is a parameter.
    """

    def __init__(self, driver: Any) -> None:
        self._driver = driver

    @classmethod
    def connect(cls, url: str, user: str, password: SecretStr) -> Neo4jGraph:
        from neo4j import AsyncGraphDatabase

        return cls(
            AsyncGraphDatabase.driver(
                url, auth=(user, password.get_secret_value()), connection_timeout=5
            )
        )

    async def close(self) -> None:
        await self._driver.close()

    @staticmethod
    def _label(tenant_id: str) -> str:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", tenant_id):
            raise ValueError("unsafe tenant id")
        # Underscores are not allowed in a tenant's name, so two cannot share a label.
        return f"T_{tenant_id.replace('-', '_')}"

    async def _run(self, query: str, **parameters: Any) -> list[dict[str, Any]]:
        records, _, _ = await self._driver.execute_query(query, parameters_=parameters)
        return [r.data() for r in records]

    async def put(self, tenant_id: str, edges: Iterable[Edge]) -> None:
        label = self._label(tenant_id)
        groups: dict[tuple[NodeKind, EdgeKind, NodeKind], list[dict[str, Any]]] = {}
        for e in edges:
            groups.setdefault((e.start.kind, e.kind, e.end.kind), []).append(
                {
                    "a": e.start.key,
                    "b": e.end.key,
                    "source": e.source,
                    "confidence": e.confidence,
                    "slack": e.slack_days,
                }
            )
        for (start, kind, end), rows in groups.items():
            await self._run(
                f"UNWIND $rows AS row "
                f"MERGE (a:{label}:{start} {{key: row.a}}) "
                f"MERGE (b:{label}:{end} {{key: row.b}}) "
                f"MERGE (a)-[r:{kind} {{source: row.source}}]->(b) "
                f"SET r.confidence = row.confidence, r.slack_days = row.slack",
                rows=rows,
            )

    async def drop(self, tenant_id: str, source: str) -> int:
        label = self._label(tenant_id)
        rows = await self._run(
            f"MATCH (:{label})-[r {{source: $source}}]->(:{label}) DELETE r RETURN count(r) AS n",
            source=source,
        )
        # A node that nothing refers to any more would outlive the document it came from.
        await self._run(f"MATCH (n:{label}) WHERE NOT (n)--() DELETE n")
        return int(rows[0]["n"]) if rows else 0

    async def edges(
        self,
        tenant_id: str,
        nodes: Sequence[Node] | None = None,
        *,
        kinds: Sequence[EdgeKind] | None = None,
        inbound: bool = False,
    ) -> list[Edge]:
        label = self._label(tenant_id)
        near = "b" if inbound else "a"
        rows = await self._run(
            f"MATCH (a:{label})-[r]->(b:{label}) "
            f"WHERE ($kinds IS NULL OR type(r) IN $kinds) AND ($nodes IS NULL OR "
            f"any(n IN $nodes WHERE n[0] IN labels({near}) AND n[1] = {near}.key)) "
            "RETURN labels(a) AS al, a.key AS a, type(r) AS kind, labels(b) AS bl, b.key AS b, "
            "r.source AS source, r.confidence AS confidence, r.slack_days AS slack",
            kinds=None if kinds is None else [str(k) for k in kinds],
            nodes=None if nodes is None else [[str(n.kind), n.key] for n in nodes],
        )
        return _ordered(
            Edge(
                start=Node(self._kind(r["al"], label), r["a"]),
                kind=EdgeKind(r["kind"]),
                end=Node(self._kind(r["bl"], label), r["b"]),
                source=r["source"],
                confidence=r["confidence"],
                slack_days=r["slack"],
            )
            for r in rows
        )

    @staticmethod
    def _kind(labels: list[str], tenant_label: str) -> NodeKind:
        return NodeKind(next(name for name in labels if name != tenant_label))
