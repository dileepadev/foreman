"""Questions no single passage answers.

Which orders does a late part reach? Nothing says so anywhere. It follows from who
is part of what. Every walk has a depth limit and never enters a node twice, because
a bill of materials entered by hand will contain a loop one day.

See ``docs/retrieval.md`` section 7.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict

from foreman.rag.graph.store import Edge, EdgeKind, GraphStore, Node, NodeKind

__all__ = ["Community", "Route", "between", "communities", "neighbourhood", "reach"]

MAX_DEPTH = 6
#: Below this, an edge was read out of a text and nobody has confirmed it.
TRUSTED = 0.9

#: A delay travels along these. An order for the late part itself is the cause, not a casualty.
DELAY = (EdgeKind.COMPONENT_OF, EdgeKind.BUILT_IN)
#: A part that is withdrawn altogether also touches the orders already placed for it.
WITHDRAWAL = (*DELAY, EdgeKind.ORDERED_IN, EdgeKind.SCHEDULED_FOR, EdgeKind.DELIVERS_TO)


class Route(BaseModel):
    """How a node was reached, one edge at a time."""

    model_config = ConfigDict(frozen=True)

    start: Node
    edges: tuple[Edge, ...]

    @property
    def end(self) -> Node:
        return self.edges[-1].end if self.edges else self.start

    @property
    def confidence(self) -> float:
        worst = 1.0
        for edge in self.edges:
            worst *= edge.confidence
        return worst

    @property
    def slack_days(self) -> int:
        return sum(e.slack_days for e in self.edges)

    def __str__(self) -> str:
        text = str(self.start)
        for edge in self.edges:
            doubt = "" if edge.confidence >= TRUSTED else f", unconfirmed {edge.confidence:.0%}"
            text += f" -{edge.kind}{doubt}-> {edge.end}"
        return text


async def reach(
    store: GraphStore,
    tenant_id: str,
    start: Node,
    kinds: Sequence[EdgeKind],
    *,
    max_depth: int = MAX_DEPTH,
) -> list[Route]:
    """Everything downstream, each by its shortest route. One query a hop, not one a node."""
    found: dict[Node, Route] = {start: Route(start=start, edges=())}
    frontier = [start]
    for _ in range(max_depth):
        if not frontier:
            break
        reached: list[Node] = []
        for edge in await store.edges(tenant_id, frontier, kinds=kinds):
            if edge.end not in found:
                before = found[edge.start]
                found[edge.end] = Route(start=start, edges=(*before.edges, edge))
                reached.append(edge.end)
        frontier = reached
    return [route for node, route in found.items() if node != start]


async def neighbourhood(
    store: GraphStore, tenant_id: str, node: Node, *, hops: int = 2
) -> list[Edge]:
    """Every edge within a couple of steps, in both directions."""
    seen, frontier = {node}, [node]
    found: dict[tuple[Node, EdgeKind, Node, str], Edge] = {}
    for _ in range(min(hops, MAX_DEPTH)):
        near = [
            *await store.edges(tenant_id, frontier),
            *await store.edges(tenant_id, frontier, inbound=True),
        ]
        found |= {(e.start, e.kind, e.end, e.source): e for e in near}
        touched = dict.fromkeys(n for e in near for n in (e.start, e.end))
        frontier = [n for n in touched if n not in seen]
        seen.update(frontier)
        if not frontier:
            break
    return list(found.values())


async def between(
    store: GraphStore, tenant_id: str, one: Node, other: Node, *, max_depth: int = MAX_DEPTH
) -> list[Edge] | None:
    """The shortest chain of edges that connects two things, whichever way they point."""
    came: dict[Node, tuple[Node, Edge] | None] = {one: None}
    frontier = [one]
    for _ in range(max_depth):
        if other in came or not frontier:
            break
        out = await store.edges(tenant_id, frontier)
        back = await store.edges(tenant_id, frontier, inbound=True)
        reached = []
        for here, there, edge in [(e.start, e.end, e) for e in out] + [
            (e.end, e.start, e) for e in back
        ]:
            if there not in came:
                came[there] = (here, edge)
                reached.append(there)
        frontier = reached
    if other not in came:
        return None
    chain: list[Edge] = []
    step = came[other]
    while step is not None:
        chain.append(step[1])
        step = came[step[0]]
    return chain[::-1]


class Community(BaseModel):
    model_config = ConfigDict(frozen=True)

    members: tuple[Node, ...]
    summary: str


async def communities(store: GraphStore, tenant_id: str) -> list[Community]:
    """Groups that belong together, each described by what is in it.

    Label propagation with ties settled by name, so the same graph always gives the
    same groups. The summary is counted, not written: a model has nothing to add to it
    and could get it wrong.
    """
    edges = await store.edges(tenant_id)
    near: dict[Node, Counter[Node]] = defaultdict(Counter)
    for edge in edges:
        near[edge.start][edge.end] += 1
        near[edge.end][edge.start] += 1
    label = {node: node for node in near}
    for _ in range(20):
        changed = False
        for node in sorted(near):
            votes: Counter[Node] = Counter()
            for other, n in near[node].items():
                votes[label[other]] += n
            best = min(votes, key=lambda c: (-votes[c], c))
            if votes[best] > votes[label[node]] or (
                votes[best] == votes[label[node]] and best < label[node]
            ):
                label[node], changed = best, True
        if not changed:
            break
    groups: dict[Node, list[Node]] = defaultdict(list)
    for node, name in label.items():
        groups[name].append(node)
    found = [_describe(sorted(members), near) for members in groups.values()]
    return sorted(found, key=lambda c: (-len(c.members), c.members))


def _describe(members: Sequence[Node], near: dict[Node, Counter[Node]]) -> Community:
    kinds = Counter(n.kind for n in members)
    counts = ", ".join(f"{n} {kind}" for kind, n in sorted(kinds.items()))
    centre = min(members, key=lambda n: (-sum(near[n].values()), n))
    suppliers = [n.key for n in members if n.kind is NodeKind.SUPPLIER]
    text = f"{len(members)} linked records ({counts}), centred on {centre}."
    if suppliers:
        text += f" Suppliers: {', '.join(suppliers)}."
    return Community(members=tuple(members), summary=text)
