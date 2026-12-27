"""Puts the parts together. The only module that knows all of them.

Everything has a default that needs no service and no key. Passing paths makes
the same system durable: runs, reviews, audit and traces survive a restart.
"""

from __future__ import annotations

import atexit
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from foreman.agent.gateway import LocalGateway, ToolGateway
from foreman.agent.memory.episodic import EpisodicMemory
from foreman.agent.review_queue import ReviewQueue
from foreman.agent.tool_registry import ToolRegistry
from foreman.agent.toolset import register_tools
from foreman.connectors.erp import SuppressedErp
from foreman.connectors.mocks.erp import ErpLedger
from foreman.connectors.mocks.world import World
from foreman.connectors.suite import MockSystems, Systems, connect_mocks
from foreman.core.config import Settings
from foreman.governance.audit import AuditLog
from foreman.governance.controls import Controls
from foreman.governance.registry import GovernanceRegistry
from foreman.ingestion.library import DocumentLibrary
from foreman.ingestion.pipeline import IngestionPipeline, load_folder
from foreman.mcp_server.handlers import build_server
from foreman.mcp_server.server import McpServer
from foreman.models.agent_state import HumanDecision, LineStatus
from foreman.models.labels import Label, LabelSource
from foreman.models.tenancy import Principal
from foreman.notify.webhook import WebhookNotifier
from foreman.obs.labels import LabelStore
from foreman.obs.tracing import JsonlSink, MemorySink, Span, Tracer, TraceSink
from foreman.obs.warehouse import Warehouse
from foreman.providers.base import EmbeddingProvider, LLMProvider
from foreman.providers.cache import ResponseCache
from foreman.providers.mock import HashEmbedder, MockProvider
from foreman.providers.registry import routed
from foreman.rag.embeddings import CachedEmbedder
from foreman.rag.generator import Generator, GroundedAnswer
from foreman.rag.graph.build import DocumentEdges, GraphImpact
from foreman.rag.graph.store import GraphStore, MemoryGraph, Neo4jGraph
from foreman.rag.index import LocalIndex, SearchIndex
from foreman.rag.retriever import Retriever
from foreman.runtime.authority import policy_in_force, policy_write_check
from foreman.runtime.intake import PortalIntake
from foreman.runtime.native import NativeRuntime
from foreman.runtime.patterns import PATTERNS
from foreman.runtime.protocol import RunHandle, Runtime
from foreman.runtime.steps import Deps
from foreman.runtime.store import RunStore
from foreman.scenarios import DOCUMENTS, all_worlds
from foreman.scenarios.model import competent_model
from foreman.security.guardrails.action import ToolRateGuardrail
from foreman.security.guardrails.base import ActionGuardrail
from foreman.security.mcp_threats import ToolPins
from foreman.security.privacy import Erasable, ErasureReport, ErasureService, Redactor
from foreman.utils.clock import Clock, SystemClock
from foreman.utils.idempotency import InMemoryDedupeStore, SqliteDedupeStore
from foreman.utils.sqlite import Database

__all__ = ["Foreman", "Paths", "Shadow", "build", "from_settings"]


@dataclass(frozen=True)
class Paths:
    """Where a durable system keeps its files."""

    database: Path
    traces: Path
    audit: Path
    warehouse: Path

    @classmethod
    def under(cls, folder: Path) -> Paths:
        return cls(
            folder / "foreman.db",
            folder / "traces",
            folder / "audit.jsonl",
            folder / "warehouse",
        )

    @classmethod
    def from_settings(cls, settings: Settings) -> Paths:
        prefix = "sqlite:///"
        if not settings.run_store_url.startswith(prefix):
            raise ValueError(f"FOREMAN_RUN_STORE_URL must start with {prefix}")
        return cls(
            Path(settings.run_store_url.removeprefix(prefix)),
            Path(settings.trace_dir),
            Path(settings.audit_log),
            Path(settings.warehouse_dir),
        )


@dataclass(frozen=True)
class Shadow:
    """A runtime that cannot write, and what it would have written."""

    runtime: NativeRuntime
    erp: SuppressedErp


@dataclass
class Foreman:
    """A working system, and handles on the parts a caller may need."""

    deps: Deps
    registry: ToolRegistry
    systems: Systems
    mocks: MockSystems
    controls: Controls
    traces: JsonlSink | MemorySink
    erasure: ErasureService
    pins: ToolPins
    library: DocumentLibrary
    graph: GraphImpact
    labels: LabelStore
    database: Database
    guards: tuple[ActionGuardrail, ...] = ()
    #: Tells another system about lines that need a person, when there is one to tell.
    notifier: WebhookNotifier | None = None
    #: Which runtime drives a run, and how its agent thinks.
    runtime_name: str = "native"
    pattern: str = "react"
    #: Where LangGraph keeps its place. ``None`` keeps it in memory.
    positions: Path | None = None
    _positions: Any = field(default=None, repr=False)

    async def answer(self, principal: Principal, question: str) -> GroundedAnswer:
        """Answer from the documents this principal may read, or say they do not say."""
        await self.library.ready(principal.tenant_id)
        return await Generator(self.library.retriever, self.deps.model).answer(principal, question)

    async def decide(
        self,
        run_id: str,
        decision: HumanDecision,
        *,
        needless: bool = False,
        runtime: Runtime | None = None,
    ) -> RunHandle:
        """Resume a run with a person's decision, and keep what it says about the escalation.

        ``needless`` is the reviewer saying this did not need them. Without that,
        nobody could tell a careful agent from a timid one.
        """
        before = await self.deps.store.load(run_id, tenant_id=decision.reviewer.tenant_id)
        waiting = [x.line_id for x in before.lines(LineStatus.ESCALATED)]
        handle = await (runtime or self.runtime).resume(run_id, decision)
        covered = decision.line_ids if decision.line_ids is not None else waiting
        await self.labels.add(
            Label(
                tenant_id=decision.reviewer.tenant_id,
                run_id=run_id,
                line_id=line_id,
                source=LabelSource.REVIEW,
                needs_human=not needless,
                by=decision.reviewer.principal_id,
                note=decision.note,
                at=self.deps.clock.now(),
            )
            for line_id in covered
        )
        return handle

    async def forget(self, tenant_id: str, entity_id: str, *, by: str) -> ErasureReport:
        """Erase something from every store. The record of it holds a hash and not the name."""
        report = await self.erasure.erase(tenant_id, entity_id)
        await self.deps.audit.arecord(
            tenant_id=tenant_id,
            principal=by,
            action="erase",
            decision="complete" if report.complete else "incomplete",
            reason=", ".join(f"{name}: {count}" for name, count in report.removed.items()),
            payload=entity_id,
        )
        return report

    async def expire(self, tenant_id: str, before: datetime, *, by: str) -> dict[str, int]:
        """Delete what is finished and older than ``before``. Open work is kept, however old."""
        removed = await self.erasure.expire(tenant_id, before)
        await self.deps.audit.arecord(
            tenant_id=tenant_id,
            principal=by,
            action="expire",
            decision="complete",
            reason=", ".join(f"{name}: {count}" for name, count in removed.items()),
            payload=before.isoformat(),
        )
        return removed

    def spans(self, tenant_id: str, run_id: str) -> list[Span]:
        """A run's trace, wherever it is kept."""
        if isinstance(self.traces, JsonlSink):
            return self.traces.read(tenant_id, run_id)
        return [s for s in self.traces.of_run(run_id) if s.tenant_id == tenant_id]

    def shadow(self) -> Shadow:
        """The same system with nowhere to write. Reads are real and decisions are real."""
        erp = SuppressedErp(self.systems.erp)
        reviews = ReviewQueue(clock=self.deps.clock)
        registry = ToolRegistry(
            guards=self.guards,
            approvals=reviews,
            controls=self.controls,
            tracer=self.deps.tracer,
        )
        register_tools(
            registry,
            replace(self.systems, erp=erp),
            reviews,
            write_check=policy_write_check(self.deps.policy),
            contracts=self.library,
            impact=self.graph,
        )
        deps = replace(
            self.deps,
            gateway=LocalGateway(registry),
            store=RunStore(clock=self.deps.clock),
            reviews=reviews,
            audit=AuditLog(clock=self.deps.clock),
            episodic=EpisodicMemory(clock=self.deps.clock),
            governance=GovernanceRegistry(clock=self.deps.clock),
            mode="shadow",
        )
        return Shadow(runtime=NativeRuntime(deps), erp=erp)

    @property
    def runtime(self) -> Runtime:
        """The configured one."""
        return self.runtime_named(self.runtime_name)

    def runtime_named(
        self, name: str, *, pattern: str | None = None, deps: Deps | None = None
    ) -> Runtime:
        chosen, deps = PATTERNS[pattern or self.pattern](), deps or self.deps
        if name == "native":
            return NativeRuntime(deps, chosen)
        if name != "langgraph":
            raise ValueError(f"no runtime {name!r}")
        from foreman.runtime.langgraph_runtime import LangGraphRuntime, Positions

        if self._positions is None:
            self._positions = Positions(self.positions)
        return LangGraphRuntime(deps, self._positions, chosen)

    def with_tools(self, registry: ToolRegistry) -> Runtime:
        """The same runtime, reaching its tools another way."""
        deps = replace(self.deps, gateway=LocalGateway(registry))
        return self.runtime_named(self.runtime_name, deps=deps)

    def empty_registry(self) -> ToolRegistry:
        """Somewhere to put another server's tools, with this system's checks in front."""
        return ToolRegistry(
            approvals=self.deps.reviews,
            audit=self.deps.audit,
            controls=self.controls,
            tracer=self.deps.tracer,
        )

    def mcp_server(self) -> McpServer:
        """Foreman's tools for other agents, behind the same checks as its own."""
        return build_server(
            self.registry,
            systems=self.systems,
            reviews=self.deps.reviews,
            store=self.deps.store,
            audit=self.deps.audit,
            clock=self.deps.clock,
        )


def build(
    *,
    world: World | None = None,
    model: LLMProvider | None = None,
    paths: Paths | None = None,
    clock: Clock | None = None,
    documents: Path = DOCUMENTS,
    index: SearchIndex | None = None,
    graph: GraphStore | None = None,
    embedder: EmbeddingProvider | None = None,
    guards: Sequence[ActionGuardrail] = (),
    extra_sinks: Sequence[TraceSink] = (),
    tool_calls_per_minute: int = 1200,
    portal_requests_per_minute: int = 600,
    webhook: tuple[str, SecretStr] | None = None,
    runtime: str = "native",
    pattern: str = "react",
    models: Settings | None = None,
) -> Foreman:
    """Assemble Foreman over the mock systems. In memory unless given ``paths``.

    ``model`` answers everything. With ``models`` it answers only for the provider called
    ``mock``, and those settings say who is asked before it.
    """
    clock = clock or SystemClock()
    guards = (ToolRateGuardrail(tool_calls_per_minute, clock=clock), *guards)
    world = world if world is not None else all_worlds()
    db = Database(paths.database if paths else None)
    traces: JsonlSink | MemorySink = JsonlSink(paths.traces) if paths else MemorySink()
    # Contact names come from the CRM, because no pattern can recognise a name.
    redactor = Redactor(known_names=[c.name for c in world.contacts.values()])
    tracer = Tracer([traces, *extra_sinks], clock=clock, redactor=redactor)
    audit = AuditLog(paths.audit if paths else None, clock)
    ledger = ErpLedger(paths.database if paths else None)
    systems, mocks = connect_mocks(
        world,
        clock=clock,
        tracer=tracer,
        ledger=ledger,
        portal_requests_per_minute=portal_requests_per_minute,
    )
    reviews = ReviewQueue(db, clock=clock)
    controls = Controls(db, audit=audit, clock=clock)
    dedupe = (
        SqliteDedupeStore(paths.database, clock=clock)
        if paths
        else InMemoryDedupeStore(clock=clock)
    )
    # In memory there is no earlier version to have changed from.
    policy = policy_in_force(audit if paths else None)
    edges = graph if graph is not None else MemoryGraph()
    impact = GraphImpact(edges, systems, clock=clock)
    vectors = CachedEmbedder(embedder or HashEmbedder(), db)
    chunks = index if index is not None else LocalIndex(db)
    library = DocumentLibrary(
        IngestionPipeline(chunks, vectors, listeners=[DocumentEdges(edges)]),
        Retriever(chunks, vectors, clock=clock, tracer=tracer),
        lambda: load_folder(documents),
        db=db,
    )
    answers: LLMProvider = model or MockProvider(competent_model())
    cached: ResponseCache | None = None
    if models:
        answers, cached = routed(
            models,
            db,
            script=answers,
            tracer=tracer,
            audit=audit,
            controls=controls,
            embedder=embedder or HashEmbedder(),
            clock=clock,
        )
    registry = ToolRegistry(
        guards=guards,
        approvals=reviews,
        audit=audit,
        controls=controls,
        dedupe=dedupe,
        tracer=tracer,
    )
    register_tools(
        registry,
        systems,
        reviews,
        write_check=policy_write_check(policy),
        contracts=library,
        impact=impact,
    )
    systems.on_breaker_change(withdraw=registry.withdraw, restore=registry.restore)
    gateway: ToolGateway = LocalGateway(registry)
    store = RunStore(db, clock=clock)
    episodic = EpisodicMemory(db, clock=clock)
    deps = Deps(
        gateway=gateway,
        intake=PortalIntake(systems.portal),
        model=answers,
        store=store,
        reviews=reviews,
        audit=audit,
        tracer=tracer,
        clock=clock,
        episodic=episodic,
        governance=GovernanceRegistry(db, clock),
        controls=controls,
        policy=policy,
        confirmed_as=systems.erp.confirmed_as,
    )
    notifier = None
    if webhook:
        notifier = WebhookNotifier(*webhook, db=db, clock=clock, redactor=redactor, audit=audit)
        reviews.subscribe(notifier.review_changed)
    labels = LabelStore(db)
    stores: list[Erasable] = [
        reviews,
        episodic,
        labels,
        library,
        impact,
        *([notifier] if notifier else []),
        *([cached] if cached else []),
        *([traces] if isinstance(traces, JsonlSink) else []),
        # Only when there is one, so forgetting does not need the analytics packages.
        *([Warehouse(paths.warehouse)] if paths and paths.warehouse.exists() else []),
        # Last: it is the one that knows which runs belong to whom.
        store,
    ]
    return Foreman(
        deps=deps,
        registry=registry,
        systems=systems,
        mocks=mocks,
        controls=controls,
        traces=traces,
        erasure=ErasureService(stores, store),
        pins=ToolPins(db, clock),
        library=library,
        graph=impact,
        labels=labels,
        database=db,
        guards=guards,
        notifier=notifier,
        runtime_name=runtime,
        pattern=pattern,
        positions=paths.database.with_name("positions.db") if paths else None,
    )


def _services(settings: Settings) -> dict[str, Any]:
    """The optional parts that are switched on. Each replaces one that needs no service."""
    found: dict[str, Any] = {}
    if settings.embedding_model:
        from foreman.providers.local import OllamaEmbedder

        found["embedder"] = OllamaEmbedder(settings.embedding_model, settings.ollama_base_url)
    if settings.enable_pgvector and settings.pgvector_url:
        from foreman.rag.pgvector_store import PgVectorIndex

        found["index"] = PgVectorIndex(settings.pgvector_url)
    if settings.enable_graph_store and settings.neo4j_password:
        found["graph"] = Neo4jGraph.connect(
            settings.neo4j_url, settings.neo4j_user, settings.neo4j_password
        )
    if settings.enable_langfuse and settings.langfuse_public_key and settings.langfuse_secret_key:
        from foreman.obs.langfuse_export import langfuse_sink

        sink = langfuse_sink(
            settings.langfuse_host, settings.langfuse_public_key, settings.langfuse_secret_key
        )
        # It sends from a thread of its own, and a short command would end before it did.
        atexit.register(sink.close)
        found["extra_sinks"] = [sink]
    return found


def from_settings(settings: Settings, **changes: Any) -> Foreman:
    """The system the settings describe, kept on disk."""
    webhook = None
    if settings.webhook_url and settings.webhook_secret:
        webhook = (settings.webhook_url, settings.webhook_secret)
    options: dict[str, Any] = {
        "paths": Paths.from_settings(settings),
        "documents": Path(settings.documents_dir) if settings.documents_dir else DOCUMENTS,
        "tool_calls_per_minute": settings.tool_calls_per_minute,
        "webhook": webhook,
        "runtime": settings.runtime,
        "pattern": settings.pattern,
        "models": settings,
        **_services(settings),
    }
    return build(**(options | changes))
