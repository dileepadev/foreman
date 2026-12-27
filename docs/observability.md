# Observability

> Status: built. Tracing, the warehouse, the KPIs and the Langfuse export all run. Alerts are printed by a command; nothing sends them anywhere by itself.

You cannot debug what you cannot see, and you cannot improve what you do not measure. In an agentic system this is more acute than usual: the failure is rarely a stack trace. It is a plausible answer that happens to be wrong.

## Table of contents

1. [Why agent observability is different](#1-why-agent-observability-is-different)
2. [The trace](#2-the-trace)
3. [OpenTelemetry and Langfuse](#3-opentelemetry-and-langfuse)
4. [The warehouse](#4-the-warehouse)
5. [Metrics](#5-metrics)
6. [Silent errors](#6-silent-errors)
7. [Analytics](#7-analytics)
8. [Performance](#8-performance)
9. [Alerting](#9-alerting)

---

## 1. Why agent observability is different

| Traditional service | Agent system |
| --- | --- |
| Failures raise | Failures return a confident answer |
| A request has one path | A run has a path the model chose |
| Latency is the performance metric | Latency, tokens **and cost** |
| Logs explain what happened | Logs must explain **why** a decision was made |
| Success is a 200 | Success is a correct decision, which may be unknowable at the time |

The consequence: a trace has to capture **reasoning and decision provenance**, not just calls and timings. "Escalated" is not an observation. "Escalated because `PRICE_TOL_003` fired at 4.2% variance on a line worth 8,336, having retrieved clause 2 of contract CTR-1002" is.

---

## 2. The trace

Append-only, one per run, capturing every step.

```python
class Span(BaseModel):
    run_id: str
    span_id: str
    parent_span_id: str | None
    kind: SpanKind          # RUN | AGENT_STEP | TOOL_CALL | LLM_CALL | RULE_EVAL | RETRIEVAL
                            # GUARDRAIL | CONNECTOR | HANDOFF | ROUTING
    name: str
    started_at: datetime
    duration_ms: int
    status: Literal["ok", "error"]
    attributes: dict[str, Any]
    tenant_id: str
    trace_schema_version: str
```

Per-kind attributes:

| Kind | Attributes |
| --- | --- |
| `RUN` | Runtime, pattern, mode, order value, and at the end: status, stop reason, steps, tokens, cost, how each line ended |
| `AGENT_STEP` | Step index, and what was compacted to fit |
| `LLM_CALL` | Provider, model, tier, prompt version and fingerprint, input/output/cached tokens, cost, cache hit |
| `TOOL_CALL` | Arguments (masked), `mutates`, connector, whether it was replayed, error kind |
| `RULE_EVAL` | Line, rule ID and version, observed values, outcome — **the provenance of the decision** |
| `RETRIEVAL` | Mode, how many were asked for, supplier, returned chunk IDs |
| `GUARDRAIL` | Guardrail name, verdict, rule or flags, reason |
| `CONNECTOR` | System, HTTP status, retries |
| `HANDOFF` | The typed request a supervisor gave a worker, and the typed result |
| `ROUTING` | Which provider was passed over, and why |

A retrieval span does not say how many documents the caller may *not* see. That number would tell a reader of the trace that they exist.

### The schema is a contract

Three consumers depend on it: the review UI, the warehouse, and the evaluation suite (golden traces are recorded runs replayed as assertions). Because of the third, **a breaking change to the trace schema is a breaking change to the product** — it is versioned, and migrations are written.

### Local first

The default sink is append-only JSONL on disk. No service, no key, no network. `foreman trace <run-id>` renders it as a readable tree:

```text
run run_798689239b414e5c  ·  price-variance  ·  ESCALATED  ·  COMPLETED  ·  77ms  ·  $0.0000  ·  5 steps  ·  7845 tokens

├─ step 1 gather  11ms
│  ├─ tool   get_purchase_order       PO-1002                read  3ms
│  ├─ tool   get_supplier             SUP-1002               read  2ms
│  └─ tool   get_shipment             PO-1002                read  1ms
├─ step 2 extract  5ms
│  └─ llm    extract                  mock/mock-1  in 525 out 152  $0.0000  extract@v1  3ms
├─ step 3 reconcile  2ms
│  ├─ rule   PRICE_TOL_003 v3         L1  ESCALATE_BUYER  price_variance=0.042, line_value=8336  0ms
│  └─ rule   PRICE_TOL_001 v3         L2  AUTO_CONFIRM  price_variance=0, line_value=220  0ms
├─ step 4 turn  44ms
│  ├─ llm    decide                   mock/mock-1  in 3183 out 64  $0.0000  order_agent@v1  1ms
│  ├─ tool   search_contracts         SUP-1002               read  35ms
│  │  └─ find   search                   hybrid  found CTR-1002#2, CTR-1002-A1#2, CTR-1002#3, CTR-1002#4  2ms
│  └─ tool   confirm_order_line       PO-1002/L2             write  16ms
└─ step 5 turn  9ms
   ├─ llm    decide                   mock/mock-1  in 3821 out 100  $0.0000  order_agent@v1  1ms
   └─ tool   escalate_to_buyer        PO-1002/L1             write  4ms
```

An unreadable trace is just a log file. The renderer is not a nice-to-have; it is what makes the trace usable during development, which is when most of its value is realised.

---

## 3. OpenTelemetry and Langfuse

Spans are exported in OpenTelemetry shape, so any OpenTelemetry-compatible backend works and no single vendor is essential.

**Langfuse** is the backend used when `FOREMAN_ENABLE_LANGFUSE` is on, because it understands LLM-specific concepts natively — generations with token counts and cost, prompt versions, and scores attached to traces. Self-hosted via `docker compose`, so the zero-budget constraint holds.

| Foreman concept | OTel | Langfuse |
| --- | --- | --- |
| Run | Trace | Trace |
| Agent step | Span | Span |
| Model call | Span with `gen_ai.*` attributes | Generation |
| Tool call | Span | Span |
| Evaluation result | — | Score |
| Golden scenario set | — | Not sent. The suite lives in the repository, next to the code it tests |

The export is our own sink, `obs/langfuse_export.py`. It turns a finished span into an OpenTelemetry one and hands it to the standard OTLP exporter, so there is one tracer and not two ([ADR-020](decisions.md#adr-020--traces-leave-as-otlp-not-through-the-langfuse-sdk)). The Langfuse client is used for scores and nothing else. What leaves has already been redacted. The JSONL sink remains active alongside it — **a dropped trace is never acceptable**, and an observability backend being down must never lose the record of a decision.

---

## 4. The warehouse

Traces answer "what happened in this run". Analytics answers "what is happening across runs". Those are different queries and different stores.

DuckDB over Parquet, in a medallion layout, because it needs no server and reads Parquet directly.

| Layer | Content | Grain |
| --- | --- | --- |
| **Bronze** | Raw spans as ingested | One row per span |
| **Silver** | Joined, typed, deduplicated: runs, model calls, tool calls, HTTP calls, decisions, guardrails, labels | One row each |
| **Gold** | Aggregates: runs and cost, tools, rules | Per day × tenant × scenario × model, or tool, or rule |

Why this and not "just query the JSONL": bronze is immutable and reprocessable, silver absorbs schema evolution, and gold is what dashboards and CI read. When the trace schema changes, silver's transformation is updated and bronze is reprocessed with `foreman warehouse rebuild` — the history is not lost and not rewritten.

Two things leave bronze: what `foreman erase` removes because a person asked, and what `foreman expire` removes because it is old. Everything above it is rebuilt afterwards.

The CI gate does not read the warehouse. It compares each run with its recorded trajectory, which lives in the repository, so a clean checkout can judge itself ([evaluation.md](evaluation.md) §9).

---

## 5. Metrics

Except for the last row of the last table, all of these come from `foreman metrics`. A number nobody could measure is printed as `not measured`, never as zero.

### Outcome

| Metric | Definition | Target |
| --- | --- | --- |
| `auto_resolution_rate` | Runs completed with no human | Up, subject to precision |
| `escalation_rate` | Runs routed to a human | Context-dependent |
| `escalation_precision` | Escalations a human agreed with | ≥ 0.90 |
| `escalation_recall` | Cases needing a human that got one | ≥ 0.99 |
| `silent_error_rate` | Wrong completions not flagged | **0** |
| `block_rate` | Runs unable to proceed | Down |

### Behaviour

| Metric | Why it is watched |
| --- | --- |
| `steps_per_run` (p50, p95) | A rising p95 means the agent is wandering |
| `tool_failure_rate` by tool | Isolates a bad connector from a bad agent |
| `connector_retry_rate` | Rising retries precede an outage |
| `cycle_detection_rate` | Should be near zero; a rise means a prompt or tool regression |
| `stop_reasons` | `MAX_STEPS` climbing is a warning, not a statistic |
| `guardrail_triggers` by guardrail | A spike in injection flags is a security signal |

### Cost and performance

| Metric | Target |
| --- | --- |
| `cost_per_run` (mean, p95) | < $0.02 mean. Measured with real prices and scripted answers: 0.015 |
| `tokens_per_run` | Tracked; input/output/cached split |
| `cached_token_share`, `cache_hit_rate` | Tracked; the vendor's prompt cache and our own response cache |
| `small_tier_share` | The aim was ~80%. The golden suite measures 63% ([models.md](models.md) §4) |
| `run_latency` (p50, p95, p99) | p95 < 2s mock, < 30s local |
| Review queue age | `foreman reviews --stats`. Rising age means the humans are the bottleneck |

### Paired reporting

`auto_resolution_rate` and `silent_error_rate` are always reported together, because they move in opposite directions and either alone is misleading. Loosening thresholds always raises automation and always raises silent errors. `foreman metrics` prints them next to each other, with how many lines anybody checked.

---

## 6. Silent errors

The metric the whole system is organised around.

**Definition:** a run that completed without escalating, whose decision was wrong.

Why it dominates: an over-escalation costs a buyer two minutes and is visible, measurable and tunable. A silent wrong confirmation enters the ledger, is discovered at reconciliation weeks later, and destroys confidence in the system permanently. They are not symmetric and must not be traded off as if they were.

### Detection

| Source | Latency | Coverage |
| --- | --- | --- |
| Golden suite | Immediate | Known scenarios only |
| Groundedness checking | Immediate | Values the document does not contain |
| Shadow mode against human decisions | Days | Broad, pre-deployment |
| Downstream reconciliation feedback | Weeks | The ground truth |
| Human spot audit of auto-resolved runs | Sampled | The honest check: `foreman audit next`, then `foreman audit answer` |

The spot audit matters most. A sample of auto-resolved runs is reviewed by a human who does not see the agent's reasoning first. Without it, silent errors are by definition invisible — that is what makes them silent. Any system reporting a silent-error rate without a sampling mechanism is reporting the rate of errors it already knew about.

---

## 7. Analytics

Questions the tables are built to answer:

| Question | Serves |
| --- | --- |
| Which scenario has the worst automation rate? | Where to improve next |
| Which tool fails most, and against which connector? | Integration triage |
| What does a run cost by scenario and tier mix? | Cost optimisation |
| Which rules fire most, and which never fire? | Dead policy detection |
| How long do escalations wait? | Whether the review queue is staffed |
| Is auto-resolution improving without silent errors rising? | The only question that matters overall |

"Which rules never fire" is quietly one of the most valuable, and `foreman rules` answers it. A rule that has not fired in six months is either dead policy or a bug in its condition, and both are worth knowing.

---

## 8. Performance

### Latency budget, mock provider

These are budgets, not measurements. `tests/test_performance.py` holds a whole run to them. The run in §2 took 77ms.

| Segment | Budget |
| --- | --- |
| Auth, admission, rate check | 10ms |
| Context assembly (cached connectors) | 100ms |
| Extraction | 200ms |
| Reconcile + rules | 5ms |
| Retrieval, when invoked | 200ms |
| Write | 50ms |
| Trace and record | 20ms |

The rule-based work takes almost no time at all. **Latency is inference and network, which is why routing to smaller models improves latency and cost together.**

### Profiling

| Question | Method |
| --- | --- |
| Where does wall-clock go? | Span durations from the trace |
| Which calls could be parallel? | Dependency analysis of the span tree |
| Where is the p99 coming from? | Percentile breakdown per span kind |
| Is retrieval or generation slow? | Separate spans, always |

Because the trace already carries per-span durations, performance analysis is a warehouse query rather than a separate profiling exercise.

---

## 9. Alerting

`foreman metrics --compare baseline` works these out and prints them. There is no pager behind it: a scheduler has to run the command and read the result.

Alert on **rate of change and on business outcomes**, not on individual events. A single failed tool call is not an incident; a tool failure rate tripling in an hour is.

| Alert | Condition | Severity |
| --- | --- | --- |
| Silent error detected | Any confirmed instance | **Critical** |
| Unauthorised write attempt | Any | **Critical** |
| Runs stopped by a budget | Any | High |
| Escalation precision drop | > 10% below baseline | High |
| Tool failure rate spike | 3× baseline | High |
| Cycle detection rate rise | > 1% of runs | Medium |
| Cost per run rise | > 50% above baseline | Medium |

Two more have commands of their own: `foreman reviews --stats` for items past their time, and `foreman drift` for inputs and outcomes that moved.

Responses for each: [runbook.md](runbook.md).
