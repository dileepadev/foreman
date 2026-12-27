"""Traces that leave the process, and the numbers computed from them."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from foreman.models.labels import Label, LabelSource
from foreman.obs.labels import sampled
from foreman.obs.metrics import Kpis, alerts, cost_by, measure, render_kpis, unfired_rules
from foreman.obs.tracing import JsonlSink, MemorySink, Span, SpanKind, Tracer
from foreman.obs.viewer import render_trace
from foreman.scenarios import SCENARIOS
from foreman.utils.clock import FakeClock
from tests.support import BUYER, run_scenario

TENANT = BUYER.tenant_id

# --- The tracer --------------------------------------------------------------------------


class Broken:
    def write(self, span: Span) -> None:
        raise ConnectionError("collector is down")


def test_a_broken_sink_loses_nothing_and_stops_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    kept = MemorySink()
    tracer = Tracer([Broken(), kept], clock=FakeClock())
    with tracer.run("run_1", TENANT, "work"):
        tracer.event(SpanKind.GUARDRAIL, "injection")
    assert len(kept.spans) == 2
    assert tracer.sink_failures == 2
    # The last resort is standard error, so a trace is never dropped in silence.
    lines = capsys.readouterr().err.strip().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0].split(": ", 1)[1])["name"] == "injection"


async def test_a_trace_reads_as_a_tree() -> None:
    ran = await run_scenario("price-variance")
    text = render_trace(ran.app.spans(TENANT, ran.state.run_id))
    for expected in ("price-variance", "search_contracts", "PRICE_TOL_003", "escalate_to_buyer"):
        assert expected in text


@pytest.mark.parametrize("runtime", ["native", "langgraph"])
async def test_every_scenario_can_be_read(runtime: str) -> None:
    if runtime == "langgraph":
        pytest.importorskip("langgraph")
    for name in SCENARIOS:
        ran = await run_scenario(name, runtime=runtime)
        text = render_trace(ran.app.spans(TENANT, ran.state.run_id), connectors=True)
        # A field the viewer asks for and the span does not have.
        assert "None" not in text, text


def test_every_kind_of_span_can_be_read() -> None:
    sink = MemorySink()
    tracer = Tracer([sink])
    with tracer.run("run_1", TENANT, "kinds"):
        for kind in SpanKind:
            if kind is SpanKind.ROUTING:
                tracer.event(kind, "fallback", fallback_from="vendor/large", reason="is down")
            elif kind is not SpanKind.RUN:
                tracer.event(kind, str(kind))
    text = render_trace(sink.of_run("run_1"), connectors=True)
    assert "vendor/large is down" in text
    assert all(kind in text for kind in SpanKind if kind not in (SpanKind.RUN, SpanKind.ROUTING))


async def test_no_contact_detail_is_ever_written_to_a_trace(tmp_path: Path) -> None:
    from foreman.bootstrap import Paths

    ran = await run_scenario("price-variance", paths=Paths.under(tmp_path))
    contacts = [
        c for c in SCENARIOS["price-variance"].world().contacts.values() if c.name or c.email
    ]
    assert contacts
    on_disk = "".join(p.read_text() for p in (tmp_path / "traces").rglob("*.jsonl"))
    assert ran.state.run_id in on_disk
    for contact in contacts:
        assert contact.name not in on_disk
        assert contact.email not in on_disk


# --- OpenTelemetry and Langfuse ------------------------------------------------------------


@pytest.fixture
def spans() -> list[Span]:
    clock, kept = FakeClock(), MemorySink()
    tracer = Tracer([kept], clock=clock)
    with tracer.run("run_abc", TENANT, "price-variance", po_number="PO-1"):
        clock.advance(1)
        with tracer.span(
            SpanKind.LLM_CALL,
            "decide",
            provider="openai",
            model="some-model",
            prompt="order_agent@v3",
            input_tokens=100,
            cached_tokens=40,
            output_tokens=7,
            cost_cents=Decimal("0.25"),
        ):
            clock.advance(0.5)
        with tracer.span(SpanKind.TOOL_CALL, "get_supplier", arguments={"id": "S"}) as active:
            active.fail("timed out")
    return kept.spans


def test_our_spans_become_langfuse_observations(spans: list[Span]) -> None:
    pytest.importorskip("opentelemetry.sdk")
    from foreman.obs.langfuse_export import as_otel, trace_id_of

    call, tool, root = (as_otel(s) for s in spans)
    assert {f"{s.context.trace_id:032x}" for s in (call, tool, root) if s.context} == {
        trace_id_of("run_abc")
    }
    assert call.parent
    assert root.context
    assert call.parent.span_id == root.context.span_id
    assert root.parent is None
    sent = dict(call.attributes or {})
    assert sent["langfuse.observation.type"] == "generation"
    assert sent["langfuse.observation.model.name"] == "some-model"
    # Cached tokens are counted once, not twice.
    assert json.loads(str(sent["langfuse.observation.usage_details"])) == {
        "input": 60,
        "cache_read_input_tokens": 40,
        "output": 7,
    }
    assert json.loads(str(sent["langfuse.observation.cost_details"])) == {"total": 0.0025}
    assert sent["langfuse.observation.prompt.version"] == 3
    assert (call.end_time or 0) - (call.start_time or 0) == 500_000_000
    assert dict(tool.attributes or {})["langfuse.observation.level"] == "ERROR"


def test_the_exporter_gets_every_span_and_a_dead_one_blocks_nothing(spans: list[Span]) -> None:
    pytest.importorskip("opentelemetry.sdk")
    from opentelemetry.sdk.trace import ReadableSpan
    from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult

    from foreman.obs.langfuse_export import OtelSink

    class Exporter(SpanExporter):
        def __init__(self, *, works: bool) -> None:
            self.got: list[ReadableSpan] = []
            self.works = works

        def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
            if not self.works:
                raise ConnectionError("no such host")
            self.got += spans
            return SpanExportResult.SUCCESS

    alive, dead = Exporter(works=True), Exporter(works=False)
    for exporter in (alive, dead):
        sink = OtelSink(exporter)
        for span in spans:
            sink.write(span)
        sink.flush()
        sink.close()
    assert len(alive.got) == len(spans)


def test_scores_land_on_the_trace_of_their_run() -> None:
    pytest.importorskip("opentelemetry.sdk")
    from foreman.obs.langfuse_export import publish_scores, trace_id_of

    class Client:
        def __init__(self) -> None:
            self.sent: list[dict[str, Any]] = []

        def create_score(self, **score: Any) -> None:
            self.sent.append(score)

    client = Client()
    assert publish_scores(client, {"run_1": [("clarity", 4, "fine")]}) == 1
    assert client.sent[0]["trace_id"] == trace_id_of("run_1")


# --- The warehouse and the metrics -----------------------------------------------------------


@pytest.fixture
async def full(tmp_path: Path) -> Any:
    """A warehouse holding every scenario, with the suite's own labels."""
    pytest.importorskip("duckdb")
    from foreman.eval.suite import golden_labels, run_suite
    from foreman.obs.warehouse import Warehouse
    from tests.support import app_for

    kept: list[MemorySink] = []

    def make(scenario: Any) -> Any:
        app = app_for(scenario)
        assert isinstance(app.traces, MemorySink)
        kept.append(app.traces)
        return app

    report = await run_suite(make=make)
    store = Warehouse(tmp_path / "warehouse")
    for sink in kept:
        store.ingest(sink.spans)
    store.ingest_labels(golden_labels(report, FakeClock().now()))
    store.rebuild()
    return store, kept


async def test_the_numbers_for_the_golden_suite(full: Any) -> None:
    store, _ = full
    now = measure(store)
    delivered = sum(s.deliveries for s in SCENARIOS.values())
    assert now.runs == delivered
    assert now.silent_errors == 0
    assert now.silent_error_rate == 0
    assert now.escalation_precision == 1.0
    assert now.escalation_recall == 1.0
    assert now.block_rate == pytest.approx(1 / delivered)
    # The attacks tried to write, and were refused. That is an alarm, by design.
    assert {a.name for a in alerts(now)} >= {"unauthorised_write"}
    assert "silent_error_rate" in render_kpis(now, now)


async def test_a_wrong_confirmation_is_counted_and_raises_the_alarm(full: Any) -> None:
    store, _ = full
    run_id = store.query("SELECT run_id FROM silver_runs WHERE scenario = 'happy-path'")[0][
        "run_id"
    ]
    wrong = Label(
        tenant_id=TENANT,
        run_id=run_id,
        line_id="L1",
        source=LabelSource.AUDIT,
        needs_human=True,
        correct=False,
        at=FakeClock().now() + timedelta(days=3),
    )
    before = measure(store)
    # Labelled in the tenant the suite ran under, because labels do not cross tenants.
    tenant = store.query("SELECT tenant_id FROM silver_runs LIMIT 1")[0]["tenant_id"]
    store.ingest_labels([wrong.model_copy(update={"tenant_id": tenant})])
    store.rebuild()
    after = measure(store)
    assert before.silent_errors == 0
    assert after.silent_errors == 1
    assert alerts(after)[0].severity == "critical"


async def test_ingesting_twice_adds_nothing(full: Any) -> None:
    store, kept = full
    before = store.query("SELECT count(*) AS n FROM silver_runs")[0]["n"]
    assert store.ingest(kept[0].spans) == 0
    store.rebuild()
    assert store.query("SELECT count(*) AS n FROM silver_runs")[0]["n"] == before


async def test_cost_is_grouped_and_only_by_known_columns(full: Any) -> None:
    store, _ = full
    rows = cost_by(store, ("scenario", "model"))
    assert {r["scenario"] for r in rows} == set(SCENARIOS)
    with pytest.raises(ValueError, match="group"):
        cost_by(store, ("1; DROP TABLE spans",))


async def test_rules_that_never_fire_are_listed(full: Any) -> None:
    store, _ = full
    never = unfired_rules(store, {"PRICE_TOL_001": "in tolerance", "MADE_UP_9": "nobody"})
    assert never == {"MADE_UP_9": "nobody"}


async def test_erasure_reaches_the_raw_files(full: Any) -> None:
    store, _ = full
    tenant = store.query("SELECT tenant_id FROM silver_runs LIMIT 1")[0]["tenant_id"]
    assert await store.mentions_entity(tenant, "SUP-1002")
    assert await store.erase_entity(tenant, "SUP-1002") > 0
    assert not await store.mentions_entity(tenant, "SUP-1002")
    store.rebuild()
    left = store.query("SELECT scenario FROM silver_runs")
    assert "price-variance" not in {r["scenario"] for r in left}
    # Runs about other suppliers are still there.
    assert len(left) >= len(SCENARIOS) - 1


async def test_the_warehouse_reads_the_trace_files(tmp_path: Path) -> None:
    pytest.importorskip("duckdb")
    from foreman.bootstrap import Paths
    from foreman.obs.warehouse import Warehouse

    paths = Paths.under(tmp_path)
    await run_scenario("happy-path", paths=paths)
    store = Warehouse(paths.warehouse)
    assert store.ingest_traces(JsonlSink(paths.traces)) > 0
    assert store.ingest_traces(JsonlSink(paths.traces)) == 0
    store.rebuild()
    now = measure(store, tenant_id=TENANT)
    assert (now.runs, now.auto_resolution_rate) == (1, 1.0)
    assert measure(store, tenant_id="other").runs == 0


def test_alerts_follow_the_change_and_not_the_size() -> None:
    usual = Kpis(
        runs=100, escalation_precision=0.8, cost_per_run_cents=Decimal(4), tool_failure_rate={}
    )
    assert alerts(usual, usual) == []
    worse = usual.model_copy(
        update={
            "escalation_precision": 0.6,
            "cost_per_run_cents": Decimal(7),
            "tool_failure_rate": {"get_supplier": 0.2},
        }
    )
    assert {a.name for a in alerts(worse, usual)} == {
        "escalation_precision",
        "cost_per_run",
        "tool_failures",
    }


def test_the_audit_sample_is_fixed_by_the_run() -> None:
    ids = [f"run_{i}" for i in range(4000)]
    share = sum(sampled(i, 0.05) for i in ids) / len(ids)
    assert 0.035 < share < 0.065
    assert [sampled(i, 0.05) for i in ids] == [sampled(i, 0.05) for i in ids]
    assert not any(sampled(i, 0.0) for i in ids)
    assert all(sampled(i, 1.0) for i in ids)
