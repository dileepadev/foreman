"""Spans: what happened, in what order, and why.

The span format is a contract. The review view, the warehouse and the golden
suite all read it, so ``TRACE_SCHEMA_VERSION`` changes when its shape does.

The JSONL sink needs nothing installed and no service running, because a dropped
trace is never acceptable.

See ``docs/observability.md`` section 2.
"""

from __future__ import annotations

import json
import re
import sys
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

from foreman.core.jsonsafe import dumps, loads
from foreman.security.privacy import Redactor
from foreman.utils.clock import Clock, SystemClock
from foreman.utils.text import mentions

__all__ = [
    "TRACE_SCHEMA_VERSION",
    "ActiveSpan",
    "JsonlSink",
    "MemorySink",
    "Span",
    "SpanKind",
    "TraceSink",
    "Tracer",
]

TRACE_SCHEMA_VERSION = "1.0"

_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


class SpanKind(StrEnum):
    RUN = "RUN"
    AGENT_STEP = "AGENT_STEP"
    TOOL_CALL = "TOOL_CALL"
    LLM_CALL = "LLM_CALL"
    RULE_EVAL = "RULE_EVAL"
    RETRIEVAL = "RETRIEVAL"
    GUARDRAIL = "GUARDRAIL"
    CONNECTOR = "CONNECTOR"
    HANDOFF = "HANDOFF"
    #: A provider was passed over, and why.
    ROUTING = "ROUTING"


class Span(BaseModel):
    run_id: str
    span_id: str
    parent_span_id: str | None
    kind: SpanKind
    name: str
    started_at: datetime
    duration_ms: int
    status: Literal["ok", "error"]
    attributes: dict[str, Any] = Field(default_factory=dict)
    tenant_id: str
    trace_schema_version: str = TRACE_SCHEMA_VERSION


class TraceSink(Protocol):
    def write(self, span: Span) -> None: ...


class MemorySink:
    def __init__(self) -> None:
        self.spans: list[Span] = []

    def write(self, span: Span) -> None:
        self.spans.append(span)

    def of_run(self, run_id: str) -> list[Span]:
        return [s for s in self.spans if s.run_id == run_id]


class JsonlSink:
    """One append-only file per run, in one folder per tenant."""

    name = "traces"

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)

    def path(self, tenant_id: str, run_id: str) -> Path:
        # Both come from outside, and both end up in a file path.
        if not (_SAFE_ID.match(tenant_id) and _SAFE_ID.match(run_id)):
            raise ValueError("unsafe tenant or run id")
        return self.root / tenant_id / f"{run_id}.jsonl"

    def write(self, span: Span) -> None:
        path = self.path(span.tenant_id, span.run_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(dumps(span) + "\n")

    def read(self, tenant_id: str, run_id: str) -> list[Span]:
        path = self.path(tenant_id, run_id)
        if not path.exists():
            return []
        lines = path.read_text(encoding="utf-8").splitlines()
        return [Span.model_validate(loads(line)) for line in lines if line]

    def runs(self, tenant_id: str) -> list[str]:
        """Run IDs, oldest first."""
        folder = self.root / tenant_id
        if not folder.is_dir():
            return []
        files = sorted(folder.glob("*.jsonl"), key=lambda p: (p.stat().st_mtime, p.name))
        return [p.stem for p in files]

    def find(self, run_id: str) -> list[Span]:
        """Look a run up by ID or unique prefix, across tenants. For the local CLI only."""
        if not _SAFE_ID.match(run_id) or not self.root.is_dir():
            return []
        matches = sorted(self.root.glob(f"*/{run_id}*.jsonl"))
        exact = [m for m in matches if m.stem == run_id]
        chosen = exact or matches
        if len(chosen) != 1:
            return []
        return self.read(chosen[0].parent.name, chosen[0].stem)

    async def erase_entity(self, tenant_id: str, entity_id: str) -> int:
        removed = 0
        for run_id in self.runs(tenant_id):
            path = self.path(tenant_id, run_id)
            if mentions(path.read_text(encoding="utf-8"), entity_id):
                path.unlink()
                removed += 1
        return removed

    async def mentions_entity(self, tenant_id: str, entity_id: str) -> bool:
        return any(
            mentions(self.path(tenant_id, r).read_text(encoding="utf-8"), entity_id)
            for r in self.runs(tenant_id)
        )

    async def expire(self, tenant_id: str, before: datetime) -> int:
        removed = 0
        for run_id in self.runs(tenant_id):
            spans = self.read(tenant_id, run_id)
            if spans and max(s.started_at for s in spans) < before:
                self.path(tenant_id, run_id).unlink()
                removed += 1
        return removed


class ActiveSpan:
    """A span in progress. Attributes can be added until it ends."""

    def __init__(self, span_id: str, attributes: dict[str, Any]) -> None:
        self.span_id = span_id
        self.attributes = attributes
        self.status: Literal["ok", "error"] = "ok"

    def set(self, **attributes: Any) -> None:
        self.attributes.update(attributes)

    def fail(self, reason: str) -> None:
        self.status = "error"
        self.attributes["error"] = reason


class _Context(BaseModel):
    run_id: str
    tenant_id: str
    parent: str | None = None


_current: ContextVar[_Context | None] = ContextVar("foreman_trace_context", default=None)


class Tracer:
    """Creates spans and hands them to every sink.

    Outside a run there is nowhere to attach a span, so nothing is recorded. That
    lets a connector or a retriever be used on its own from a script.
    """

    def __init__(
        self,
        sinks: Sequence[TraceSink] = (),
        *,
        clock: Clock | None = None,
        redactor: Redactor | None = None,
    ) -> None:
        self.sinks = tuple(sinks)
        self.redactor = redactor or Redactor()
        self._clock = clock or SystemClock()
        self.sink_failures = 0

    @contextmanager
    def run(
        self, run_id: str, tenant_id: str, name: str, **attributes: Any
    ) -> Iterator[ActiveSpan]:
        token = _current.set(_Context(run_id=run_id, tenant_id=tenant_id))
        try:
            with self.span(SpanKind.RUN, name, **attributes) as span:
                yield span
        finally:
            _current.reset(token)

    @contextmanager
    def span(self, kind: SpanKind, name: str, **attributes: Any) -> Iterator[ActiveSpan]:
        active = ActiveSpan(uuid.uuid4().hex[:16], attributes)
        context = _current.get()
        if context is None:
            yield active
            return
        started_at, started = self._clock.now(), self._clock.monotonic()
        token = _current.set(context.model_copy(update={"parent": active.span_id}))
        try:
            yield active
        except BaseException as exc:
            active.fail(f"{type(exc).__name__}: {exc}")
            raise
        finally:
            _current.reset(token)
            self._emit(
                Span(
                    run_id=context.run_id,
                    span_id=active.span_id,
                    parent_span_id=context.parent,
                    kind=kind,
                    name=name,
                    started_at=started_at,
                    duration_ms=round((self._clock.monotonic() - started) * 1000),
                    status=active.status,
                    # Redacted here, before any sink sees it, so raw data never lands.
                    attributes=self.redactor.value(json.loads(dumps(active.attributes))),
                    tenant_id=context.tenant_id,
                )
            )

    def event(self, kind: SpanKind, name: str, **attributes: Any) -> None:
        """A span with no duration, for something that simply happened."""
        with self.span(kind, name, **attributes):
            pass

    def _emit(self, span: Span) -> None:
        for sink in self.sinks:
            try:
                sink.write(span)
            except Exception as exc:
                # A sink that is down must not take the run with it, and must not
                # lose the span either. Standard error is the last resort.
                self.sink_failures += 1
                reason = f"trace sink {type(sink).__name__} failed ({type(exc).__name__})"
                print(f"{reason}: {dumps(span)}", file=sys.stderr)
