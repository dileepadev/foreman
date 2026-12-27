"""The same spans, sent to Langfuse or to any other OpenTelemetry backend.

A second sink beside the JSONL one and never instead of it. Our span becomes an
OpenTelemetry span with the attributes Langfuse reads: a model call turns into a
generation, a guardrail into an event, and anything else into a span.

What is sent has already been redacted, because the tracer does that before any
sink sees it. See ``docs/observability.md`` section 3.
"""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any, Protocol

from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter
from opentelemetry.sdk.util.instrumentation import InstrumentationScope
from opentelemetry.trace import SpanContext, TraceFlags
from opentelemetry.trace import SpanKind as OtelKind
from opentelemetry.trace.status import Status, StatusCode
from pydantic import SecretStr

from foreman import __version__
from foreman.core.jsonsafe import dumps
from foreman.obs.tracing import Span, SpanKind

__all__ = ["OtelSink", "as_otel", "langfuse_sink", "publish_scores", "trace_id_of"]

_RESOURCE = Resource.create({"service.name": "foreman", "service.version": __version__})
_SCOPE = InstrumentationScope("foreman", __version__)
_CENTS = Decimal(100)

#: What each kind is called over there. Anything unlisted is a plain span.
_OBSERVATION = {
    SpanKind.LLM_CALL: "generation",
    SpanKind.TOOL_CALL: "tool",
    SpanKind.RETRIEVAL: "retriever",
    SpanKind.GUARDRAIL: "guardrail",
    SpanKind.RULE_EVAL: "event",
    SpanKind.RUN: "agent",
}


def trace_id_of(run_id: str) -> str:
    """One trace per run, and the same one if it is sent again."""
    return hashlib.sha256(run_id.encode()).hexdigest()[:32]


def _context(run_id: str, span_id: str) -> SpanContext:
    return SpanContext(
        trace_id=int(trace_id_of(run_id), 16),
        span_id=int(span_id, 16),
        is_remote=False,
        trace_flags=TraceFlags(TraceFlags.SAMPLED),
    )


def _plain(value: Any) -> str | int | float | bool:
    return value if isinstance(value, str | int | float | bool) else dumps(value)


def _attributes(span: Span) -> dict[str, str | int | float | bool]:
    held = {k: v for k, v in span.attributes.items() if v is not None}
    out = {f"foreman.{k}": _plain(v) for k, v in held.items()}
    out |= {
        "foreman.kind": span.kind.value,
        "foreman.run_id": span.run_id,
        "foreman.tenant_id": span.tenant_id,
        "foreman.trace_schema": span.trace_schema_version,
        "session.id": str(held.get("po_number", span.run_id)),
        "langfuse.observation.type": _OBSERVATION.get(span.kind, "span"),
        "langfuse.trace.tags": dumps([span.tenant_id]),
    }
    if span.kind is SpanKind.RUN:
        out["langfuse.trace.name"] = span.name
    if span.status == "error":
        out["langfuse.observation.level"] = "ERROR"
        out["langfuse.observation.status_message"] = str(held.get("error", ""))
    if span.kind is SpanKind.TOOL_CALL:
        out["langfuse.observation.input"] = dumps(held.get("arguments"))
        out["langfuse.observation.output"] = dumps(held.get("result"))
    if span.kind is SpanKind.LLM_CALL and "model" in held:
        read, cached = int(held.get("input_tokens", 0)), int(held.get("cached_tokens", 0))
        written = int(held.get("output_tokens", 0))
        out |= {
            "gen_ai.operation.name": "chat",
            "gen_ai.provider.name": str(held.get("provider", "")),
            "gen_ai.request.model": str(held["model"]),
            "gen_ai.usage.input_tokens": read,
            "gen_ai.usage.output_tokens": written,
            "langfuse.observation.model.name": str(held["model"]),
            "langfuse.observation.usage_details": dumps(
                {"input": read - cached, "cache_read_input_tokens": cached, "output": written}
            ),
            "langfuse.observation.cost_details": dumps(
                {"total": float(Decimal(str(held.get("cost_cents", 0))) / _CENTS)}
            ),
        }
        name, _, version = str(held.get("prompt", "")).partition("@")
        out["langfuse.observation.prompt.name"] = name
        if version.lstrip("v").isdigit():
            out["langfuse.observation.prompt.version"] = int(version.lstrip("v"))
    return out


def as_otel(span: Span) -> ReadableSpan:
    start = int(span.started_at.timestamp() * 1_000_000_000)
    failed = span.status == "error"
    return ReadableSpan(
        name=span.name,
        context=_context(span.run_id, span.span_id),
        parent=_context(span.run_id, span.parent_span_id) if span.parent_span_id else None,
        resource=_RESOURCE,
        attributes=_attributes(span),
        kind=OtelKind.CLIENT if span.kind is SpanKind.LLM_CALL else OtelKind.INTERNAL,
        status=Status(StatusCode.ERROR, str(span.attributes.get("error", "")))
        if failed
        else Status(StatusCode.OK),
        start_time=start,
        end_time=start + span.duration_ms * 1_000_000,
        instrumentation_scope=_SCOPE,
    )


class OtelSink:
    """Hands spans to an exporter on its own thread, so a slow backend slows nothing."""

    def __init__(self, exporter: SpanExporter, *, queue_size: int = 2048) -> None:
        self._processor = BatchSpanProcessor(exporter, max_queue_size=queue_size)

    def write(self, span: Span) -> None:
        self._processor.on_end(as_otel(span))

    def flush(self, timeout_seconds: float = 5.0) -> bool:
        return self._processor.force_flush(round(timeout_seconds * 1000))

    def close(self) -> None:
        self._processor.shutdown()  # type: ignore[no-untyped-call]


def langfuse_sink(host: str, public_key: SecretStr, secret_key: SecretStr) -> OtelSink:
    """A sink for a Langfuse server, over its OpenTelemetry endpoint."""
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    pair = f"{public_key.get_secret_value()}:{secret_key.get_secret_value()}"
    token = base64.b64encode(pair.encode()).decode()
    return OtelSink(
        OTLPSpanExporter(
            endpoint=f"{host.rstrip('/')}/api/public/otel/v1/traces",
            headers={"Authorization": f"Basic {token}"},
            timeout=5,
        )
    )


class ScoreClient(Protocol):
    """The one method used from the Langfuse client."""

    def create_score(self, *, name: str, value: float, trace_id: str, comment: str) -> Any: ...


def publish_scores(
    client: ScoreClient, scores: Mapping[str, Iterable[tuple[str, float, str]]]
) -> int:
    """Attach evaluation results, by run: ``(name, value, comment)``."""
    sent = 0
    for run_id, rows in scores.items():
        for name, value, comment in rows:
            client.create_score(
                name=name, value=value, trace_id=trace_id_of(run_id), comment=comment
            )
            sent += 1
    return sent
