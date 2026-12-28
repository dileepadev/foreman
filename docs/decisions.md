# Architecture Decisions

Engineering notes: what was chosen, what was rejected, and what the trade-off cost. Usually the most-read file in a repository, because it answers the question code cannot — *why is it like this?*

Each record is short on purpose. A decision that needs three pages of justification is usually two decisions.

| # | Decision | Status |
| --- | --- | --- |
| [001](#adr-001--business-rules-are-code-not-prompts) | Business rules are code, not prompts | Accepted |
| [002](#adr-002--two-runtimes-behind-one-protocol) | Two runtimes behind one protocol | Accepted |
| [003](#adr-003--hand-rolled-mcp-server-sdk-client) | Hand-rolled MCP server, SDK client | Accepted |
| [004](#adr-004--hybrid-retrieval-instead-of-a-vector-database) | Hybrid retrieval instead of a vector database | Accepted |
| [005](#adr-005--acl-filtering-before-scoring) | ACL filtering before scoring | Accepted |
| [006](#adr-006--single-agent-is-the-default) | Single agent is the default | Accepted |
| [007](#adr-007--idempotency-keys-are-deterministic-over-the-payload) | Idempotency keys are deterministic over the payload | Accepted |
| [008](#adr-008--the-mock-provider-is-the-default) | The mock provider is the default | Accepted |
| [009](#adr-009--uv-for-packaging) | uv for packaging | Accepted |
| [010](#adr-010--duckdb-medallion-instead-of-a-warehouse) | DuckDB medallion instead of a warehouse | Accepted |
| [011](#adr-011--the-judge-is-calibrated-before-it-is-trusted) | The judge is calibrated before it is trusted | Accepted |
| [012](#adr-012--silent-errors-outrank-visible-ones) | Silent errors outrank visible ones | Accepted |
| [013](#adr-013--source-of-truth-is-per-field) | Source of truth is per field | Accepted |
| [014](#adr-014--tenant-isolation-by-namespace-not-by-filter) | Tenant isolation by namespace, not by filter | Accepted |
| [015](#adr-015--traces-are-redacted-at-write-time) | Traces are redacted at write time | Accepted |
| [016](#adr-016--what-was-deliberately-left-out) | What was deliberately left out | Accepted |
| [017](#adr-017--one-compatibility-adapter-plus-native-adapters-where-they-pay) | One compatibility adapter, plus native adapters where they pay | Accepted |
| [018](#adr-018--our-own-bm25-over-what-the-caller-may-see) | Our own BM25, over what the caller may see | Accepted |
| [019](#adr-019--an-exact-scan-in-pgvector-not-an-approximate-index) | An exact scan in pgvector, not an approximate index | Accepted |
| [020](#adr-020--traces-leave-as-otlp-not-through-the-langfuse-sdk) | Traces leave as OTLP, not through the Langfuse SDK | Accepted |
| [021](#adr-021--shadow-mode-stops-writes-in-the-connector) | Shadow mode stops writes in the connector | Accepted |
| [022](#adr-022--foreman-checks-tokens-and-never-issues-them) | Foreman checks tokens and never issues them | Accepted |
| [023](#adr-023--a-run-is-saved-before-the-caller-hears-about-it) | A run is saved before the caller hears about it | Accepted |
| [024](#adr-024--the-graph-checkpoint-holds-a-position-and-no-facts) | The graph checkpoint holds a position and no facts | Accepted |
| [025](#adr-025--money-is-set-aside-before-a-call) | Money is set aside before a call | Accepted |
| [026](#adr-026--no-vendor-may-change-the-model) | No vendor may change the model | Accepted |
| [027](#adr-027--too-many-requests-is-not-an-outage) | Too many requests is not an outage | Accepted |
| [028](#adr-028--a-write-without-an-answer-is-its-own-outcome) | A write without an answer is its own outcome | Accepted |
| [029](#adr-029--nothing-is-published-by-a-merge) | Nothing is published by a merge | Accepted |
| [030](#adr-030--code-says-what-to-look-up) | Code says what to look up | Accepted |

---

## ADR-001 — Business rules are code, not prompts

**Context.** Tolerance bands, spend thresholds and approval routing could live in a system prompt. It is faster to write and easier to change.

**Decision.** They live in `rules/`, as versioned decision tables with IDs, owners and descriptions, and plain Python that applies them.

**Why.** A prompt rule is applied probabilistically — it will be followed most of the time, which is the worst possible reliability profile because it looks like it works. It cannot be unit tested. It cannot be versioned meaningfully. And it is not an answer an auditor accepts: "the model was told to use a 3% tolerance" is not the same statement as "a 3% tolerance was applied."

**Cost.** Policy changes require a reviewed change to a file and a deploy rather than a prompt edit. Accepted — a policy change *should* be a reviewed, tested, versioned event.

**Rejected:** prompt-embedded rules; a rules DSL (more machinery than twelve rules justify); a commercial BRMS (vastly more product than domain).

---

## ADR-002 — Two runtimes behind one protocol

**Context.** Either hand-roll the agent loop, or adopt a framework. Hand-rolling demonstrates understanding; a framework provides durability, checkpointing and human-in-the-loop resume, which this domain genuinely needs because an escalation can wait days.

**Decision.** Both, behind one `Runtime` protocol, with a shared conformance suite. `runtime/native.py` is hand-rolled, needs no extra package, and is the default everywhere. `runtime/langgraph_runtime.py` uses LangGraph and is chosen with `FOREMAN_RUNTIME=langgraph`. This record used to make it the default for the served API. Once the run store survived a restart by itself ([ADR-023](#adr-023--a-run-is-saved-before-the-caller-hears-about-it)), nothing in the API needed it.

**Why LangGraph specifically.** Four reasons:

- Runs survive a restart, because each one is checkpointed.
- `interrupt()` and `Command(resume=...)` match the review queue exactly: pause, wait for a human, carry on.
- Subgraphs and supervisor patterns cover the multi-agent work.
- The graph is explicit, with no hidden control flow. That matters in a repository whose whole point is that you can inspect the reasoning.

Its store and its tracing are not used. Episodic memory is a table of our own, and there is one tracer ([ADR-020](#adr-020--traces-leave-as-otlp-not-through-the-langfuse-sdk)).

**Cost.** Two implementations to keep in step. Mitigated by the conformance suite — a new runtime is not a runtime until it passes. Without that suite this would be sprawl rather than a decision.

**Rejected:**

| Alternative | Why not |
| --- | --- |
| Hand-rolled only | Rebuilding durable checkpointing badly teaches nothing and ships less |
| LangGraph only | Loses the demonstration that the loop is understood, and adds a dependency to the Phase 1 core |
| Pydantic AI | Excellent typing and OTel story, but weaker durable-execution and interrupt primitives, which is the requirement that decided it |
| OpenAI Agents SDK | Provider-tilted; this project is explicitly multi-provider and local-first |
| CrewAI / AutoGen | Role-play abstractions optimised for multi-agent demos; too little control over the loop |
| Temporal + custom | The right answer at real scale; far too much operational weight here |

---

## ADR-003 — Hand-rolled MCP server, SDK client

**Context.** MCP has mature SDKs. Using one for both sides would be faster.

**Decision.** The server is hand-rolled over JSON-RPC 2.0. The client uses the official SDK.

**Why.** For the server, the wire format *is* the subject: framing, lifecycle, capability negotiation, and the distinction between a protocol error and a tool error that returns `isError: true`. An SDK hides exactly those parts. For the client, the realistic enterprise case is consuming servers you did not write, and reimplementing a client teaches nothing the server did not already teach.

**Cost.** More code, and the responsibility to track spec revisions. Mitigated by an interop test: the official SDK client drives the hand-rolled server end to end. A hand-rolled server that only works against a hand-rolled client has proven nothing.

---

## ADR-004 — Hybrid retrieval instead of a vector database

**Context.** A managed vector database would be less code.

**Decision.** Dense cosine over numpy (or plain Python, where numpy is not installed) plus BM25 of our own ([ADR-018](#adr-018--our-own-bm25-over-what-the-caller-may-see)), fused with Reciprocal Rank Fusion, behind a `VectorIndex` interface with an optional pgvector backend.

**Why.** Vector search cannot reliably distinguish `WDG-003-A` from `WDG-003-B` — they embed almost identically, and in this domain that is the difference between two products. BM25 fixes it, but only with a tokeniser that preserves hyphenated alphanumerics; a default tokeniser splits both into the same tokens and reproduces the failure. Writing the fusion in fifty lines makes both facts visible, where a managed service would make them invisible and unfixable.

**Cost.** Bounded corpus size in the default configuration. Acceptable: the interface exists, and pgvector is a configuration change.

---

## ADR-005 — ACL filtering before scoring

**Context.** Filtering after retrieval is simpler and often faster.

**Decision.** The permission filter is applied to the index before scoring, always.

**Why.** Post-filtering leaks in two ways. The obvious one: top-k is consumed by documents the caller cannot see, so a permitted document ranked 11th silently disappears. The subtle one: result counts and latencies reveal that restricted documents exist. And once a restricted chunk is in the context window, it is also in the answer, in the trace, and possibly in episodic memory. Telling a model to ignore something you have already shown it is not access control.

**Cost.** The index must support filtered search efficiently, and ACL metadata must be denormalised onto every chunk rather than kept on the parent document.

---

## ADR-006 — Single agent is the default

**Context.** Multi-agent architectures are the most fashionable pattern in the field.

**Decision.** One agent unless a specific criterion is met: tool sets diverge, permissions differ, models differ, or hand-offs need supervision. Foreman includes a supervisor setup because reasons 2 and 3 apply here. Extraction should be cheap and hold no write permissions. Judging a case needs both permissions and a capable model. The trade-off is written down rather than presented as obviously correct.

**Why.** Every additional agent adds a hand-off surface, latency, 3–5× token usage from re-established context, an extra loop with its own stopping conditions, harder debugging from interleaved traces, and an attribution problem in evaluation.

**Cost.** The single-agent path handles more tool variety than a decomposed design would. Bounded by keeping the registry small and per-run allow-listed.

---

## ADR-007 — Idempotency keys are deterministic over the payload

**Context.** A UUID per attempt is simpler.

**Decision.** `sha256(tenant | operation | business_identity | normalised_payload | time_bucket)`.

**Why.** The case this exists for is a write that succeeded and whose response was lost. A per-attempt UUID makes the retry a *new* write and double-confirms the order. A deterministic key makes it recognisably the same write. It also survives a process restart — a run resumed after human review recomputes the identical key, which a run-local counter or a UUID cannot.

**Cost.** Payload normalisation must be exact and stable — field order, decimal representation, whitespace. Tested with property assertions, because a normalisation bug produces duplicate writes, silently.

**Rejected:** per-attempt UUID (defeats the purpose); server-generated key (unavailable before the call succeeds); timestamp-based (breaks on retry).

---

## ADR-008 — The mock provider is the default

**Context.** The default configuration could use a local or a hosted model.

**Decision.** `mock` in both tiers by default: a scripted, deterministic provider with no network.

**Why.** Four things follow from it. `uv sync && uv run pytest` passes on a clean clone in under a minute with no key — which is the difference between a reader who runs the tests and one who does not. CI is deterministic, so a failure means the logic changed rather than a model having a different day. CI is free, so nobody learns to skip an expensive suite. And a test failure is never ambiguous between "the code broke" and "the model drifted."

**Cost.** The mock's scripts must be maintained alongside the scenarios. Worth it — the scripts double as documentation of what a correct trajectory looks like.

---

## ADR-009 — uv for packaging

**Context.** pip + requirements, Poetry, PDM, or uv.

**Decision.** uv, with dependency groups and a committed `uv.lock`.

**Why.** A real lockfile that CI can assert against with `--locked`. Resolution fast enough that CI is not waiting on dependency installs, which keeps the full quality gate under five minutes — and a gate under five minutes is one people wait for. Dependency groups keep the base install at four packages, which makes the "runs with no services" claim structural. And one tool covers environment, install and run, so there is one command in the README rather than four.

**Cost.** Newer than Poetry; contributors may not have it. Mitigated by a one-line install in the README.

---

## ADR-010 — DuckDB medallion instead of a warehouse

**Context.** Metrics could be computed ad hoc from JSONL, or pushed to a real warehouse.

**Decision.** DuckDB over Parquet in bronze / silver / gold layers.

**Why.** Ad hoc queries over JSONL do not survive a trace-schema change: the history becomes unqueryable. A medallion layout keeps bronze immutable and reprocessable, absorbs schema evolution in the silver transformation, and gives every report the same numbers to start from. The CI gate does not use it: it compares runs with recordings in the repository. DuckDB needs no server, reads Parquet directly, and scales far past this project's data volume.

**Cost.** A transformation layer to maintain. It pays for itself the first time the trace schema changes.

---

## ADR-011 — The judge is calibrated before it is trusted

**Context.** LLM-as-judge is the standard approach for qualities that cannot be asserted.

**Decision.** Have a person grade 100 runs, report Cohen's κ per rubric dimension, and use the judge as a gate only at κ ≥ 0.80. Below that it is advisory. The tools for this are built; the 100 grades do not exist yet, so today the judge is advisory.

**Why.** An unchecked judge does not solve the trust problem. It just moves it somewhere else — you have replaced "do I trust the agent" with "do I trust the grader", and the second question is usually never asked. Judges have known, measurable biases: position, verbosity, leniency clustering, self-preference and sycophancy. Reporting agreement is the only honest way to use one.

**Cost.** 100 human labels, and re-labelling whenever the judge model changes. This is the single most tedious task in the project and the one most worth doing.

**Corollary.** The judge scores outputs, never decisions. Whether to escalate is a rule, and asking a model to grade a subtraction reintroduces probabilistic error into the deterministic core.

---

## ADR-012 — Silent errors outrank visible ones

**Context.** Tolerance thresholds trade automation rate against error rate.

**Decision.** Optimise for zero silent errors, accept over-escalation, and always report `auto_resolution_rate` and `silent_error_rate` as a pair.

**Why.** They are not symmetric. An over-escalation costs a buyer two minutes, is visible, is measurable and is tunable. A silent wrong confirmation enters the ledger, surfaces weeks later at reconciliation, and permanently destroys confidence in the system. Any single-number automation metric hides this trade, so the metrics are paired wherever they are printed.

**Cost.** Lower headline automation rate than a system tuned to look good. That is the correct trade and stating it is part of the design.

---

## ADR-013 — Source of truth is per field

**Context.** The simple design nominates one system as authoritative.

**Decision.** A field-level registry in `connectors/resolver.py`. Conflicts are returned as values, never resolved silently.

**Why.** Reality is not that simple: the ERP owns contract price, the portal owns what the supplier confirmed, logistics owns the real delivery date, the CRM owns which contract applies. A system-level nomination forces the wrong answer somewhere. The resolver also refuses to decide what a conflict *means*. That is a rule. The same disagreement can be a normal business variance in one situation and a data-quality incident in another.

**Cost.** A registry to maintain per field, and every consumer must handle `conflicts` being non-empty. Enforced by the type: `Resolved[T]` carries the list.

---

## ADR-014 — Tenant isolation by namespace, not by filter

**Context.** Tenant scoping could be a metadata filter on a shared index.

**Decision.** A separate index namespace per tenant.

**Why.** A filter is one forgotten predicate away from a cross-tenant leak, and that failure mode is silent, plausible and catastrophic. A namespace fails closed: a bug returns nothing rather than someone else's contract pricing. Given the asymmetry of consequences, the more expensive option is correct.

**Cost.** Some duplication, and per-tenant index management. Cheap relative to the failure it prevents.

---

## ADR-015 — Traces are redacted at write time

**Context.** Redaction could happen when a trace is read, keeping full fidelity on disk for debugging.

**Decision.** Redaction happens as the trace is written.

**Why.** Redaction on read means the raw personal data exists on disk, in backups, in every replica and in every copy anyone exported. An erasure request then has to chase all of them, and it will miss one. Redaction on write means it never lands, so erasure is a deletion of records rather than a hunt.

**Cost.** A redacted trace cannot be un-redacted when debugging needs the original value. Accepted, and mitigated by preserving structure and types — a redacted field still shows it was a phone number in position three.

---

## ADR-016 — What was deliberately left out

As informative as what is in. Each of these was considered and declined for a stated reason, not overlooked.

| Left out | Why |
| --- | --- |
| Fine-tuning | The bottleneck here is control and integration, not model capability. Fine-tuning would add cost, an MLOps surface and reproducibility problems while solving nothing on the critical path. |
| A web UI | The review queue is an API with a diff payload. A React front end would be the largest component in the repository and would demonstrate nothing about applied AI engineering. |
| Real vendor integrations | Requires credentials nobody reading this has, and would make the repository unrunnable. The mocks carry the realistic friction instead. |
| Kubernetes manifests | A single container and a compose file match the actual deployment. Writing manifests for a cluster that does not exist is pointless. |
| A message broker | `asyncio` queues match the scale. The interface is in place; swapping in Redis is documented in [scalability.md](scalability.md) §8. |
| Open-ended autonomy | No part of this domain benefits from an agent setting its own goals in a procurement ledger. |
| Multi-modal input | Scanned-document OCR is a real problem and an entirely separate one. Extraction is tested on text and tables. |
| Streaming token output to the reviewer | Reviewers need a diff, not a typewriter. SSE streams run *events*, not tokens. |
| A prompt-management SaaS | Prompts are versioned in code with recorded pass rates, so they move with the tests that validate them. |
| Agent-to-agent negotiation | Interesting, and unrelated to whether a purchase order was confirmed correctly. |

The pattern: **anything that adds surface without adding evidence was cut.** A repository that does a few things properly, and says plainly what it does not do, is more convincing than one that hints at everything.

---

## ADR-017 — One compatibility adapter, plus native adapters where they pay

**Context.** Foreman supports six model backends: Ollama locally, and OpenAI, Anthropic, Google, Groq and OpenRouter hosted. Three ways to span them — force everything through OpenAI-compatible endpoints, write a native adapter per vendor, or adopt a unification library.

**Decision.** A shared `openai_compat.py` adapter for the providers that genuinely speak `POST /v1/chat/completions` (OpenAI, Groq, OpenRouter), plus native adapters for Anthropic, Google and Ollama. Ollama moved to a native one because its compatible endpoint cannot set the size of the context window, and a prompt that does not fit is cut without a word. Every provider declares a `ProviderCapabilities` object, and each tier resolves to an ordered provider chain defined in configuration.

**Why.** Small models are a commodity. They are interchangeable, and the cheapest working endpoint wins. One adapter pointed at three different URLs is exactly right for them.

Large models are not a commodity. That is where prompt caching, native tool-use blocks and the vendor's own token counting are worth having. The OpenAI-compatible endpoints Anthropic and Google offer are a stripped-down translation that throws all of that away.

Paying extra for a special capability and then reaching it through a generic adapter gives you the worst of both.

The capability object is what makes the chain safe. Providers are **not** interchangeable. The failure this prevents is a quiet one. Send a tool-calling request to a model that does not support tools, and it replies with a fluent paragraph describing the call it would have made. Nothing throws an error. The router checks capabilities before dispatch instead.

**Cost.** Two adapter shapes rather than one, and a capability matrix that has to stay honest — a provider whose declared capabilities are wrong fails confusingly. Mitigated by a per-provider contract test: each provider runs the same suite and must behave as it declares, which is the provider-layer analogue of the runtime conformance suite in [ADR-002](#adr-002--two-runtimes-behind-one-protocol).

**Rejected:**

| Alternative | Why not |
| --- | --- |
| OpenAI-compatible only | Loses prompt caching, native tool blocks and accurate accounting on the one tier where the calls are expensive |
| A native adapter per provider | Three near-identical HTTP clients for three providers that already agree on the wire format |
| LiteLLM or a similar unification library | Hides exactly the capability differences the router needs to see, and its translation bugs become yours. The dependency would be reasonable in a product; here it would remove the lesson. |
| One hardcoded provider | The budget constraint makes vendor portability a requirement, not a nicety — a price change or an outage must be a config edit |

---

## ADR-018 — Our own BM25, over what the caller may see

**Context.** ADR-004 needs keyword ranking. `rank-bm25` is the usual package, and an earlier version of this design listed it.

**Decision.** BM25 is about thirty lines in `rag/index.py`, and its counts are worked out for each search over the permitted chunks only. The PostgreSQL index does the same sums in SQL, next to the rows, and a test holds the two against each other. The package is not a dependency.

**Why.** BM25 weighs a word by how rare it is in the collection. The package works that out once, over everything. A contract the caller may not open would then change the order of the ones they may, and somebody who looks closely could learn that it exists. ADR-005 says permission comes before scoring, and a word count is part of scoring.

**Cost.** The counts are worked out again for each search. At the sizes this is meant for, that is a few milliseconds.

**Rejected:** one index per combination of permissions (they multiply); accepting the leak (small, real, and impossible to notice).

---

## ADR-019 — An exact scan in pgvector, not an approximate index

**Context.** pgvector offers HNSW and IVFFlat indexes, which are much faster on large tables.

**Decision.** No approximate index. PostgreSQL scans every row the caller may read.

**Why.** An approximate index picks its candidates first and applies the filter to them afterwards. A caller who may see few documents gets fewer results than exist, or none, and nothing says so. That is the leak ADR-005 closes, coming back in as a missing answer.

**Cost.** Search time grows with the permitted part of the corpus. Past some hundreds of thousands of chunks this has to be decided again, probably with one partition per supplier.

---

## ADR-020 — Traces leave as OTLP, not through the Langfuse SDK

**Context.** The Langfuse SDK can trace a program by itself, with decorators around each function.

**Decision.** There is one tracer, ours. A sink turns each finished span into an OpenTelemetry one and sends it with the standard OTLP exporter. The Langfuse client is used only to attach scores.

**Why.** The trace is a contract with three readers (AGENTS.md), so its shape cannot depend on a vendor's SDK. Redaction happens in our tracer, before any sink, and a second tracer would be a second place to forget it. Any OTLP backend works the same way.

**Cost.** The mapping to the names Langfuse expects is ours to keep up to date. It was checked against a running Langfuse 4.

---

## ADR-021 — Shadow mode stops writes in the connector

**Context.** A shadow run must write nothing. The simple way is to take the write tools away.

**Decision.** The agent keeps all its tools. The ERP connector does not send the request, and answers as if it had been accepted.

**Why.** An agent without its write tools is a different agent, and what it does says little about the real one. Stopping at the last possible place means that every permission check, ceiling and rule before it has really run.

**Cost.** One class stands between a rehearsal and the ledger. It has no code that writes, so there is no flag to forget, and a test replays the whole history and finds the mock ERP unchanged.

---

## ADR-022 — Foreman checks tokens and never issues them

**Context.** MCP over HTTP requires OAuth 2.1. The MCP specification allows a server to be its own authorization server.

**Decision.** Foreman is a resource server and nothing more. It publishes where its authorization server is, checks the signature, issuer, audience and expiry of what it is given, and never passes a caller's token on to another system.

**Why.** Issuing tokens means passwords, consent screens, recovery and revocation. That is a product of its own, and every organisation that would use this already has one. A token meant for somebody else is refused, which is what stops one service from acting with another's authority.

**Cost.** There is nothing to log in to out of the box. The API has keys for machines, and the MCP endpoint over HTTP needs an identity provider before it accepts anybody.

---

## ADR-023 — A run is saved before the caller hears about it

**Context.** The API answers `202` with a run ID, and the work happens afterwards.

**Decision.** The run is in the store before the response leaves. The task that does the work belongs to the queue and not to the request. A run whose process has been silent for five minutes is picked up by the next one that starts or looks.

**Why.** An ID that leads nowhere is worse than an error, because the caller has stopped worrying. Saving first means that a process killed at any moment leaves a run that can be found and finished. Finishing it twice is harmless, because of ADR-007.

**Cost.** One write to disk before each answer, and up to five minutes before an interrupted run goes on. Five minutes is much longer than any single step may take, so a slow run is not mistaken for a dead one.

---

## ADR-024 — The graph checkpoint holds a position and no facts

**Context.** LangGraph saves the state of the graph after each node. The natural thing is to put the whole run in it.

**Decision.** The graph state holds the run's ID, whose turn it is, and the typed request being worked on. Every fact is in the run store, which both runtimes share.

**Why.** Two copies of a run can disagree, and then something has to decide which one is true. With one copy, either runtime can carry on a run the other began. Erasing a supplier has one place fewer to look, because the checkpoint names things and does not describe them.

**Cost.** Each node reads the run again. LangGraph's own tools for looking at past states show positions, and the trace has the rest.

---

## ADR-025 — Money is set aside before a call

**Context.** What a call costs is known only when it is over. Several runs may be calling at once.

**Decision.** Before a hosted call, the most it could cost is held against the run's limit and the day's. The real cost replaces it afterwards. A call that got no answer counts at its maximum.

**Why.** Checking what has been spent *so far* lets twenty calls through at the same moment, each of which sees room. A timeout is not free either: the vendor may have done the work and may send the bill.

**Cost.** A run can be told there is no money left while part of it is only held. Near the limit that means a few calls go to the local model earlier than they had to.

---

## ADR-026 — No vendor may change the model

**Context.** Some vendors can answer with a different model when the one asked for is busy or declines. It looks like reliability.

**Decision.** That is switched off or not asked for, everywhere. The response says which model answered, and that is what the trace, the registry and the price are based on. Falling back is Foreman's own chain and nobody else's.

**Why.** A run whose model changed in the middle cannot be compared with yesterday's, and its price is wrong. Our own chain does the same job, and it is in the trace with a reason.

**Cost.** A few calls fall back to another provider where a vendor's own replacement might have answered faster.

---

## ADR-027 — Too many requests is not an outage

**Context.** A circuit breaker counts failures and then stops asking. A `429` is an error status like the others.

**Decision.** A `429` from a business system slows the caller down and does not count towards opening the breaker. A `429` from a model vendor does count.

**Why.** A system that says "slower" is working. Opening the breaker on it withdraws the tools, and lines go to a person because we were impatient. With a model vendor there is somewhere else to go: the next provider in the chain can answer now.

**Cost.** Two rules for one status code. They sit behind one named argument in `utils/retry.py`.

---

## ADR-028 — A write without an answer is its own outcome

**Context.** A request to confirm a line can be sent and never answered. The order may or may not have changed.

**Decision.** This is neither a success nor a failure. The write is tried again with the same key, which is safe because of ADR-007. If there is still no answer, the line goes to a person with the words "this may already be written", put there by code and not by the model.

**Why.** Calling it a failure tells the reviewer that nothing happened, and they reject a line that the ERP already holds. Calling it a success is worse.

**Cost.** One more state to handle in the store, the reviews and the tests. A load test loses answers on purpose to keep it honest.

---

## ADR-029 — Nothing is published by a merge

**Context.** An earlier version of the operations document built and pushed an image on every merge to `main`.

**Decision.** Only a version tag publishes. A merge runs the same checks as a pull request, and leaves nothing behind but its reports.

**Why.** An image that anybody can pull is a release, whatever it is called. Whether to make one is a decision for a person, and a tag is how they say so. It also keeps the permission to publish in one workflow, behind one environment.

**Cost.** Trying the newest `main` means building it: `docker compose up --build foreman`.

---

## ADR-030 — Code says what to look up

**Context.** A person who gets a disputed price wants the contract clause beside it, and with a late date the orders it holds up. The first prompt left the clause out and only described the second case. A small real model made neither lookup. When a new prompt asked for the search, the same model made it three times in a row, because it could not tell that it had already been made.

**Decision.** Code works out which lookups a pending line still needs, from the rules that fired and the calls already made, and writes them into the line as `look_up_first`. The prompt says to follow that field. The model still makes the call and writes the question.

**Why.** Whether something was done already is a fact, and facts belong to code (ADR-001). It also stops lookups that cannot help: nobody can search a contract for a price that could not be read.

**Cost.** A new kind of lookup needs a line of code as well as a tool. One search is made for each run and not for each line, so two disputed prices share it.

---

## ADR-031 — The saving is held to what was measured

**Context.** The plan said that routing would save 60% against the large model alone. That was a guess, made before there was anything to measure. The golden suite shows 41%. Nine of its twelve scenarios are exceptions, and an exception is what the large model is asked about.

**Decision.** The target is 35% on the golden suite, and CI fails below it. The 60% stays in the documents as a plan that was missed.

**Why.** A target nobody expects to meet guards nothing: the saving could have dropped to 10% and the report would have said "missed", as before. Adding ordinary orders until the number reads 60% would measure the mix and not the router.

**Cost.** The new number was chosen after the result was known, so it proves nothing about the router. It only notices when things get worse. What a real week saves is still unknown.
