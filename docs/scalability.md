# Concurrency and Scalability

> Status: built, for one process. What more than one would need is an analysis (§8) and is not built.

Sync versus async, where concurrency is bounded and why, and what would have to change for this to serve real load. The targets here describe a laptop and a small container, honestly labelled — this is a reference implementation, not a capacity claim.

## Table of contents

1. [Sync and async](#1-sync-and-async)
2. [The async rules](#2-the-async-rules)
3. [Concurrency control](#3-concurrency-control)
4. [Rate limiting](#4-rate-limiting)
5. [Backpressure](#5-backpressure)
6. [Long-running work](#6-long-running-work)
7. [Caching](#7-caching)
8. [Scaling out](#8-scaling-out)
9. [Load testing](#9-load-testing)

---

## 1. Sync and async

Foreman is **async at its core with a synchronous facade**, and the choice is dictated by the workload.

An agent run is almost entirely waiting: waiting for a model, waiting for a connector, waiting for a retrieval. CPU time is negligible. That is the exact profile async I/O exists for — one process can hold hundreds of in-flight runs, because at any moment nearly all of them are blocked on something external. How many it really holds is measured in §9.

| | **Async** | **Sync** |
| --- | --- | --- |
| Used for | Everything I/O-bound: connectors, providers, the API, the agent loop | The command line |
| Mechanism | `asyncio`, `httpx.AsyncClient`, `async def` throughout | Thin `asyncio.run()` wrappers over the async API |
| Cost | Every caller must be async; one blocking call stalls everything | Serial |

### The facade

```python
# async core
handle = await app.runtime.start(request)

# the command line: one line, at the outside
state = asyncio.run(go())
```

The facade wraps the async core, never the reverse. Writing sync code and wrapping it in threads to fake async gives you the complexity of both models and the benefits of neither.

### Where sync is genuinely correct

| Work | Why sync |
| --- | --- |
| The rules engine | Pure computation, microseconds, no I/O |
| Schema validation | Same |
| Idempotency key derivation | Same |
| Reading a PDF, searching the index, a warehouse query | Blocking — they run in a thread, not in the loop |

The deterministic core is entirely synchronous, and that is a feature. It makes it trivially testable and impossible to accidentally make slow.

---

## 2. The async rules

Four rules, each of which exists because breaking it produces a bug that is hard to diagnose.

**1. Never block the event loop.** A synchronous HTTP call, a `time.sleep`, or a large CPU operation inside a coroutine stalls **every** concurrent run in the process. The symptom is baffling: unrelated requests time out and the profiler shows nothing wrong. CPU-bound work goes to a thread:

```python
blocks = await asyncio.to_thread(_extract, data, media_type)
```

**2. Every await has a timeout.** An `await` with no timeout is an unbounded wait, and a connector that hangs rather than failing will exhaust the concurrency limit and take the process with it. Timeouts are set per operation, not globally.

**3. Cancellation is cooperative and must be handled.** When a run is cancelled, in-flight work receives `CancelledError`. Cleanup goes in `finally`; `CancelledError` is never swallowed. A cancelled run that leaves a half-written state is worse than one that completed.

**4. Shared mutable state needs a lock, even in a single-threaded loop.** Async does not remove race conditions; it changes where they happen. Any `await` inside a read-modify-write sequence is a yield point where another task can interleave. The single-flight token refresh in [integration.md](integration.md) §3.4 is exactly this bug, solved.

---

## 3. Concurrency control

Limits at four levels, each protecting something different.

| Level | Limit | Protects |
| --- | --- | --- |
| Per run | Parallel tool calls | Connector rate limits |
| Per connector | Requests a second, adaptive | The downstream system |
| Per tenant | Runs in progress (`FOREMAN_MAX_RUNS_PER_TENANT`, 10) | Fair sharing |
| Per process | Runs in progress (`FOREMAN_MAX_CONCURRENT_RUNS`, 20) | Memory and the event loop |

### Bounded gather with isolation

```python
results = await bounded_gather(
    *(self.deps.gateway.call(c, context) for c in calls),
    limit=5,
    return_exceptions=True,
    timeout=30,
)
```

Two guarantees:

- **Never more than `limit` concurrent.** A 50-line order does not open 50 connections.
- **Per-item isolation.** One failure does not fail the batch. Results come back as values or exceptions, per item, and the caller decides.

Isolation is what turns "the run crashed" into "four lines confirmed, one escalated". That distinction is the difference between a system people trust and one they turn off.

### Choosing limits

Not guesses. Derived from the downstream system's published rate limit, its observed p95 latency, and Little's Law:

```text
   concurrency  ≈  target_throughput × p95_latency
```

A connector allowing 10 requests/second with a p95 of 200ms supports about 2 in flight sustainably. Setting the limit to 20 does not make it faster; it makes it return 429s.

---

## 4. Rate limiting

Two directions, both required.

### Inbound — protecting Foreman

| Limit | Scope | Response |
| --- | --- | --- |
| Requests per minute | Per caller | 429 with `Retry-After` |
| Calls of one tool per minute | Per tenant | The action goes to a person |
| Runs in progress | Per tenant | 429 with `Retry-After` |
| Every place taken and the queue full | Process | 503 with `Retry-After` |
| Tokens per day | Per tenant | 402 |
| Money per day | Process | Not refused: the hosted models are left out and the local one answers |

Token-bucket, so bursts are absorbed while the sustained rate holds. State is in-process. More than one replica would need to share it, in Redis for example, which is not built — a per-replica limiter with four replicas is a limit four times higher than the one you configured.

### Outbound — respecting others

| Mechanism | Detail |
| --- | --- |
| Client-side limiter per connector | Configured below the published limit, so 429s are rare rather than routine |
| `Retry-After` honoured | Always wins over the computed backoff |
| Adaptive throttling | A 429 halves the local rate, at most once per moment; success restores it slowly |
| Circuit breaker | Repeated failure opens the breaker and withdraws the tools. A 429 is not a failure here ([ADR-027](decisions.md#adr-027--too-many-requests-is-not-an-outage)) |

Treating 429 as a normal part of the control loop rather than an error is what separates a well-behaved client from one that gets its API key revoked.

---

## 5. Backpressure

When demand exceeds capacity, something must give. The only real choice is what.

| Strategy | Effect | Used |
| --- | --- | --- |
| **Queue** | Absorbs bursts | Yes, bounded (`FOREMAN_MAX_QUEUED_RUNS`, 100) |
| **Reject** | Fast failure with a clear signal | Yes, at the queue's limit |
| **Degrade** | The local model instead of a hosted one | Yes, under budget pressure, and the trace says so |
| Drop silently | Data loss | **Never** |
| Unbounded queue | Memory exhaustion, then everything fails at once | **Never** |

**A queue with no size limit does not fix overload. It only delays the crash.**

Here is what happens. Requests pile up. They get slower. In the end they all time out. By then the queue is full of work nobody is waiting for. Everything fails at the same moment, and nothing tells you why.

So give the queue a limit. When it is full, refuse new work and say so. The caller finds out straight away and can try again later.

Rejection carries a `Retry-After` derived from the actual queue drain rate, so a client's retry has some chance of succeeding.

---

## 6. Long-running work

An agent run takes seconds; an escalation waits days. A run interrupted for human review may outlive the process. So the request cannot own the work.

| Pattern | Use | Client sees |
| --- | --- | --- |
| **Synchronous** | Fast, bounded reads | Result in the response |
| **Run handle** | Every run | `202` and a run ID to ask about |
| **SSE stream** | Watching a run | Events as they happen |
| **MCP task** | Bulk operations over MCP | A task to poll or cancel |
| **Webhook** | A line that needs a person | A signed notice when the review opens |
| **Durable interrupt** | Human review | Run persists; resumes on decision |

The last one is why durability is a design constraint rather than an optimisation. See [agent-architecture.md](agent-architecture.md) §9, and MCP's task support in [mcp.md](mcp.md) §6.

### SSE specifics

- Heartbeat every 15s, or proxies close the connection.
- Every event carries a sequence number, so a reconnect can resume.
- The run continues if the client disconnects; the stream is a view of the work, not the work.

---

## 7. Caching

| Layer | Key | TTL | Notes |
| --- | --- | --- | --- |
| Connector reads | System + resource + params, in one tenant's connector | 60s | Short — a stale PO is a wrong decision. A read before a write skips it |
| Tolerance policy | Version | The process | Read every run, changes rarely |
| Embeddings | Content hash + model | Permanent | Deterministic per model; re-embed on model change |
| LLM exact | Messages + model + options + tenant | 1h | Only the identical question |
| LLM semantic | Embedding similarity, 0.97 | 1h | **Off by default** — see below |
| Provider prompt cache | Stable prefix | Provider-managed | Free; needs prefix stability |

Search results are not cached. A search takes milliseconds, and a cached one would have to remember who was allowed to see it.

Every key includes the tenant. A cache key without a tenant is a cross-tenant leak waiting for a collision.

### Semantic caching is dangerous here

Two questions that embed similarly can have different correct answers. "What is the tolerance for PO-9931?" and "What is the tolerance for PO-9933?" are 0.98 similar and have different answers.

Semantic caching is therefore **disabled for anything feeding a write**, available only for read-only explanatory queries, with a high threshold, and every hit is marked in the trace. Two questions that name different orders never match, however similar they are. A cache hit that returns another order's answer is a silent error, which is the failure class this system exists to eliminate.

---

## 8. Scaling out

What would change for real load. Stated as an analysis, because the reference deployment is a single container and pretending otherwise would be dishonest.

### Already in one place

The facts about a run live in the run store and nowhere else, so any process can carry on a run that another one began. What is *not* shared is below, and until it is, one process is the limit.

### What would need to change

| Component | Now | At scale | Why |
| --- | --- | --- | --- |
| Run store | SQLite | Postgres | **Not built.** Concurrent writers |
| Checkpointer | SQLite | LangGraph's Postgres one | **Not built.** Any replica must resume any run |
| Rate limiter | In-process | Redis | **Not built.** Per-replica limits multiply |
| Queue | In-process, over the run store | Redis or SQS | **Not built.** A restart loses the order and not the runs |
| Audit log | One file, chained | One chain per writer | **Not built.** Two writers cannot extend one chain |
| Vector index | SQLite, with numpy | pgvector | A setting |
| Graph | In-memory | Neo4j | A setting |
| Traces | JSONL on disk | OTel collector → backend | A setting, next to the JSONL |
| Warehouse | Local DuckDB | DuckDB over object storage | **Not built.** Data volume |

Three of these are a setting today. The others are one class each behind an interface that exists ([architecture.md](architecture.md) §8). That is the actual claim being made — not that it scales, but that the seams are in the right places.

### The real bottleneck

Not the API and not the database. It is **inference throughput and connector rate limits**, and neither is fixed by adding replicas. Scaling this system means routing more work to smaller models, caching harder, and negotiating higher limits with the systems of record.

The second bottleneck is human: the review queue. An automation rate of 85% at 10,000 confirmations a day is 1,500 escalations for humans to process. If escalation precision is poor, that queue becomes the constraint and people start approving without reading — which converts a precision problem into a silent-error problem.

---

## 9. Load testing

`scripts/load_test.py` drives the mock systems and a scripted model that waits before it answers, so runs are free and repeatable. All of it takes about a minute, and it exits with an error when a target is missed.

| Scenario | Measures |
| --- | --- |
| `sustained`: 20 runs at once | Steady-state p50/p95/p99, memory |
| `throughput`: a model that answers at once | How much work of our own a run is |
| `burst`: 100 runs at once | Queue behaviour, refusals, recovery |
| `lost-answers`: the ERP writes and does not answer | No duplicate writes |
| `lost-then-down`: the same, and then it stays silent | The line goes to a person, marked as possibly written |
| `rate-limited`: the portal's own limit | Throttling, 429 handling |
| `outage`: the ERP answers 503 | The breaker opens and recovers |
| `slow-system`: 5s p95 | Limits hold; the event loop is not starved |
| `--soak SECONDS` | Memory, file handles, connections over time |

### Targets, and what was measured

On a laptop with 8 cores, on 27 December 2026, in one process, with everything on SQLite:

| Metric | Target | Measured |
| --- | --- | --- |
| 20 runs at once, model takes 2s | p95 at most 1.25 × one run alone | 4.66s against 4.10s: 1.14 × |
| Throughput, model answers at once | ≥ 10 runs a second | 34.8 |
| Memory, 20 at once | < 500MB | 77MB |
| Recovery after a burst of 100 | Queue drains, no lost runs | 79 were refused, came back when told to, and finished |
| Longest stall of the event loop | — | 71ms |
| Duplicate writes under any fault | **0** | **0** |

A soak of 1,000 runs took 46 seconds. Memory went from 87 to 104MB, and open files from 18 to 20.

**The limit is our own work, not the waiting.** With a model that answers in 0.5s, twenty runs at once take 1.56 times as long as one alone. One process does all its thinking on one core, and at 35 runs a second that core is full. A slower core moves the limit: the same laptop on battery, held at half its clock speed, did 17 runs a second, and twenty at once took 1.33 times as long as one. That misses the target.

The last row is the one worth running the whole suite for. Everything else is performance; that one is correctness under concurrency, and it is the property that idempotency exists to guarantee.
