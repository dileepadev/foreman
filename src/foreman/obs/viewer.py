"""A trace as a tree a person can read. A trace nobody can read is just a log file."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from foreman.obs.tracing import Span, SpanKind

__all__ = ["money", "render_trace"]

_LABEL = {
    SpanKind.TOOL_CALL: "tool",
    SpanKind.LLM_CALL: "llm",
    SpanKind.RULE_EVAL: "rule",
    SpanKind.RETRIEVAL: "find",
    SpanKind.GUARDRAIL: "guard",
    SpanKind.CONNECTOR: "http",
    SpanKind.HANDOFF: "hand",
    SpanKind.ROUTING: "route",
    SpanKind.AGENT_STEP: "step",
    SpanKind.RUN: "run",
}


def money(cents: Any) -> str:
    return f"${Decimal(str(cents or 0)) / 100:.4f}"


def _duration(ms: int) -> str:
    return f"{ms}ms" if ms < 1000 else f"{ms / 1000:.1f}s"


def _describe(span: Span) -> str:
    a = span.attributes
    match span.kind:
        case SpanKind.TOOL_CALL:
            arguments = a.get("arguments") or {}
            subject = "/".join(
                str(arguments[k])
                for k in ("po_number", "line_id", "supplier_id", "sku")
                if arguments.get(k)
            )
            notes = ["write" if a.get("mutates") else "read"]
            if a.get("replayed"):
                notes.append("replayed, not written again")
            return f"{subject:<22} {', '.join(notes)}"
        case SpanKind.LLM_CALL:
            cached = f" cached {a['cached_tokens']}" if a.get("cached_tokens") else ""
            hit = f"  {a['cache_hit']} cache hit" if a.get("cache_hit") else ""
            return (
                f"{a.get('provider')}/{a.get('model')}  in {a.get('input_tokens', 0)}{cached} "
                f"out {a.get('output_tokens', 0)}  {money(a.get('cost_cents'))}"
                f"  {a.get('prompt', '')}{hit}"
            )
        case SpanKind.RULE_EVAL:
            return f"{a.get('line_id')}  {a.get('outcome')}  {a.get('observed')}"
        case SpanKind.RETRIEVAL:
            return f"{a.get('mode')}  found {', '.join(a.get('found') or []) or 'nothing'}"
        case SpanKind.GUARDRAIL:
            flags = a.get("flags")
            kinds = ", ".join(f["kind"] if isinstance(f, dict) else str(f) for f in flags or [])
            about = a.get("rule") or kinds or a.get("missing", "")
            return f"{a.get('verdict')}  {about}  {a.get('reason', '')}".rstrip()
        case SpanKind.CONNECTOR:
            retries = f"  {a['retries']} retries" if a.get("retries") else ""
            return f"{a.get('http_status', 'no answer')}{retries}"
        case SpanKind.HANDOFF:
            asked, came = a.get("request") or {}, a.get("result") or {}
            return f"{asked.get('stage')} → {came.get('outcome', 'no result')}"
        case SpanKind.ROUTING:
            return f"{a.get('fallback_from')} {a.get('reason')}"
        case _:
            compacted = a.get("compacted")
            return f"compacted {', '.join(compacted)}" if compacted else ""


def render_trace(spans: Sequence[Span], *, connectors: bool = False) -> str:
    """The run as a tree, in the order things started. HTTP calls appear on request."""
    if not spans:
        return "No spans."
    shown = [s for s in spans if connectors or s.kind is not SpanKind.CONNECTOR]
    children: dict[str | None, list[Span]] = {}
    ids = {s.span_id for s in shown}
    # A span is written when it ends, so the file is not in the order things began.
    for span in sorted(shown, key=lambda s: s.started_at):
        parent = span.parent_span_id if span.parent_span_id in ids else None
        children.setdefault(parent, []).append(span)
    out: list[str] = []
    for root in children.get(None, []):
        a = root.attributes
        head = [f"run {root.run_id}", root.name]
        if a.get("status"):
            head += [str(a["status"]), str(a.get("stop_reason"))]
        head.append(_duration(root.duration_ms))
        if "cost_cents" in a:
            head += [money(a["cost_cents"]), f"{a.get('steps')} steps", f"{a.get('tokens')} tokens"]
        out += ["  ·  ".join(head), ""]
        _tree(root, children, "", out)
        out.append("")
    return "\n".join(out).rstrip()


def _tree(
    parent: Span, children: dict[str | None, list[Span]], indent: str, out: list[str]
) -> None:
    items = children.get(parent.span_id, [])
    for position, span in enumerate(items):
        last = position == len(items) - 1
        label = _LABEL[span.kind]
        if span.kind is SpanKind.AGENT_STEP and "step" in span.attributes:
            label = f"step {span.attributes['step']}"
        text = f"{label:<6} {span.name:<24} {_describe(span)}".rstrip()
        out.append(f"{indent}{'└─' if last else '├─'} {text}  {_duration(span.duration_ms)}")
        if span.status == "error":
            branch = "   " if last else "│  "
            out.append(f"{indent}{branch}   ! {span.attributes.get('error', 'failed')}")
        _tree(span, children, indent + ("   " if last else "│  "), out)
