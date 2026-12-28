# TODO

This file tracks tasks, improvements, and features planned for upcoming updates or releases of this repository.

> [!Note]
> This list is **not exhaustive** and may change over time. Items are not necessarily in priority order.

Phases are **dependency order, not a schedule**. Each phase ends with a gate that either passes or does not — do not start a phase before the previous gate is green. Full definitions: [docs/FOREMAN_SPEC.md](docs/FOREMAN_SPEC.md#10-build-plan).

## Progress

| Phase | Scope | Status |
| --- | --- | --- |
| [Specification](#specification) | Design documentation | ✅ Complete |
| [Phase 0](#phase-0--scaffold) | Scaffold | ✅ Complete |
| [Phase 1](#phase-1--deterministic-core-and-the-agent-loop) | Deterministic core and the agent loop | ✅ Complete |
| [Phase 2](#phase-2--protocol-and-integration) | Protocol and integration | ✅ Complete |
| [Phase 3](#phase-3--knowledge) | Knowledge | ✅ Complete |
| [Phase 4](#phase-4--observability-and-evaluation) | Observability and evaluation | 🟡 Built, one item open |
| [Phase 5](#phase-5--service-security-and-governance) | Service, security and governance | ✅ Complete |
| [Phase 6](#phase-6--orchestration-models-and-delivery) | Orchestration, models and delivery | ✅ Complete |

What each phase delivered and how to see it work: [docs/phases/](docs/phases/).

## Still open for v0.1.0

- [ ] **Grade 100 runs by hand**, with `foreman judge sheet` and `foreman judge calibrate`. Until then the judge's scores decide nothing. Only a person can do this
- [x] Require `all-green` on `main`, and give the `release` and `hosted-models` environments a reviewer
- [x] **Decide about the 60% saving.** Missed at 41%, and now held to a floor of 35% in CI ([ADR-031](docs/decisions.md#adr-031--the-saving-is-held-to-what-was-measured))
- [x] A rehearsal of the release that cannot publish
- [ ] Try one hosted provider for real with `foreman eval --live`. Some offer a free key. Set a spending limit on any other. A free local model has passed all twelve scenarios
- [ ] The release itself: the date in the changelog, then the tag

## Known limits, on purpose

- One process. More than one needs a shared run store, limiter and audit log — [docs/scalability.md](docs/scalability.md#8-scaling-out)
- Nothing runs on a schedule by itself: review ageing, expiry, canaries and drift reports are commands for a scheduler — [docs/operations.md](docs/operations.md#9-sustaining-engineering)
- The reason that a reviewer reads is in the model's words. Rules and sources in it are checked, and figures are not: a small model once wrote 0.525% where the difference is 4.2%. The figures shown beside it come from code
- Webhooks go out. There is no endpoint for ones that come in
- MCP sampling and roots, and the written summary of a long history, work and are tested, and no scenario uses them
- No re-ranker and no hosted embeddings

---

## Specification

- [x] Master technical specification with capability coverage map
- [x] Architecture, layers, invariants and failure model
- [x] Process decomposition method and scenario catalogue
- [x] Agent architecture, orchestration patterns, runtime protocol
- [x] Memory tiers and compaction
- [x] Full MCP surface, transports, authorization and threat model
- [x] Enterprise integration, auth patterns and write safety
- [x] Retrieval and GraphRAG
- [x] Model routing, structured output and cost control
- [x] Security, privacy and governance
- [x] Observability and evaluation
- [x] Concurrency and scalability
- [x] Development, operations and runbook
- [x] Architecture decision records and glossary
- [x] Complete tech stack: dependency groups, versions, licences, supply chain
- [x] [AGENTS.md](AGENTS.md) — the rules, conventions, phase order and definition of done for AI coding agents, following the [agents.md](https://agents.md/) standard
- [x] [AGENTS.md](AGENTS.md) — "Asking before you act": never commit, push, merge or run a writing `gh` command without being asked

---

## Phase 0 — Scaffold

> On `main` since [PR #11](https://github.com/dileepadev/foreman/pull/11).

- [x] `uv init` with a `src/` layout — the package is `src/foreman/`, console script `foreman.cli:app`
- [x] Dependency groups per [tech-stack.md §4](docs/tech-stack.md#4-dependency-groups): `dev`, `api`, `mcp`, `graph`, `models`, `rag`, `pgvector`, `obs`
- [x] Commit `uv.lock`
- [x] `core/errors.py` — `TransientError`, `PermanentError`, `ToolError`, `PolicyViolation`, `BudgetExceeded`
- [x] `core/config.py` — settings, secrets as `SecretStr`, a feature flag per optional service
- [x] `.env.example` documenting every variable
- [x] Package directories for Phase 1 modules only
- [x] `ruff`, `mypy --strict` and `import-linter` configuration — 3 contracts kept, 0 broken
- [x] **Pre-commit hooks including secret scanning** — `pre-commit` added to `dev`, hook installed at `.git/hooks/pre-commit`, all 13 hooks pass on `--all-files`
- [x] **Gate:** `uv sync` succeeds · `uv run pytest` passes (46 tests) · `uv run mypy .` clean under `--strict` · `uv run lint-imports` 3 contracts kept

### Verified by hand

These are the checks that are awkward to automate — they involve the build, the
installed console script, or the file on disk rather than importable behaviour.

- [x] `.env.example` parses as a real `.env`, including the JSON list syntax for the provider chains
- [x] The package builds — both a wheel and a source distribution
- [x] `foreman version` and `foreman config` run, and `config` names providers with keys without printing any value

Secret masking was on this list and is now an automated test instead —
`tests/test_config.py::TestSecretsDoNotLeak` covers all five escape routes.

### Found during review — all resolved in Phase 0

- [x] ~~`pre-commit` is not installed.~~ **Fixed.** Added `pre-commit>=4.0` to the `dev` group, ran `pre-commit install`, ran `--all-files` clean. Two configuration bugs found and fixed along the way:
  - `trailing-whitespace` was stripping the two-space Markdown hard-line-break convention, which silently reformatted `CONTRIBUTING.md` and `VERSIONING.md` on first run. Reverted those files and added `args: ["--markdown-linebreak-ext=md"]` so the hook now leaves intentional line breaks alone.
  - The `ruff-pre-commit` hook was pinned to `v0.7.4` in its own isolated environment while `uv.lock` installs `0.16.7` — two different ruff versions checking the same code, free to disagree. Re-pinned to `v0.16.7` to match.
  - Proved gitleaks actually blocks a commit: staged a fake OpenAI-shaped key and a fake GitHub PAT, both caught (`generic-api-key`, `github-pat`, exit 1). A real AWS example key (`AKIAIOSFODNN7EXAMPLE`) correctly passed — it is on gitleaks' default allowlist because it is AWS's own published documentation string, not a real secret. That is the scanner working as intended, not a gap.
- [x] ~~A typo in a provider chain is silently skipped.~~ **Fixed in `core/config.py`, not deferred** — the bug lived in code that already existed, so it did not need `providers/registry.py` after all. Two layers now:
  - A `field_validator` on `tier_small` / `tier_large` rejects unknown names *at startup*, so a typo in `.env` refuses to boot rather than quietly shortening the chain. Empty chains are rejected too.
  - `provider_configured()` raises on an unknown name as a backstop. The documented behaviour is preserved exactly where it matters: a **missing credential** still returns `False` and gets skipped; only a **name that does not exist** fails.
  - `KNOWN_PROVIDERS` and `KEYLESS_PROVIDERS` are now module constants, so the registry in Phase 6 has one place to read from.
- [x] ~~Two functions have behaviour but no test.~~ **Done — 46 tests, `core/config.py` and `core/errors.py` both at 100% coverage.**
  - `tests/test_config.py` — the zero-cost default, secret masking across five escape routes, provider resolution, chain validation, field bounds.
  - `tests/test_errors.py` — the taxonomy, including that `PolicyViolation` deliberately has no `as_model_feedback()` method, because a refusal phrased as advice invites a workaround.
  - Tests are hermetic: an autouse fixture clears `FOREMAN_*` variables and runs from an empty directory, so a developer's real `.env` cannot change the result. Verified by running the suite with both a hostile env var and a stray `.env` present.
  - Mutation-tested rather than assumed: reverting the provider fix, and downgrading `SecretStr` to `str`, each turn the suite red. The masking fixture passes a plain string on purpose so that downgrade fails with "the secret leaked" instead of erroring during setup.

---

## Phase 1 — Deterministic core and the agent loop

> The bar for making the repository public. If only this ships, it is still worth having.

### Domain and state

- [x] `models/procurement.py` — `OrderLine`, `PurchaseOrder`, `ConfirmedLine`, `SupplierConfirmation`, `GoodsReceipt`
- [x] Field-level constraints throughout (`quantity: int = Field(gt=0)`); `Decimal` on every monetary path
- [x] `models/agent_state.py` — `ToolCall`, `ToolResult`, `AgentStep`, `StopReason`, `AgentState`
- [x] `models/tenancy.py` — `Tenant`, `Principal`, `Role`, `Scope`
- [x] Cycle detection: action signatures, consecutive repeats **and** two-tool oscillation over a sliding window

### Rules

- [x] `rules/tables/` and `rules/policies.py` — tolerance bands and spend thresholds, each with ID, version, owner and description
- [x] `rules/engine.py` — evaluation returning **which rule fired**, not a boolean
- [x] `rules/matching.py` — two- and three-way match, pure and total
- [x] `rules/decision_tables.py` — SME-readable tables, loaded and validated
- [x] Property tests: rules are exhaustive and unambiguous
- [x] No model call anywhere in `rules/`

### Resilience

- [x] `utils/retry.py` — `classify_http_error`, backoff with full jitter, `Retry-After` honoured
- [x] `utils/idempotency.py` — deterministic keys over the business payload plus a time bucket; dedupe store
- [x] `utils/concurrency.py` — `bounded_gather` with per-item isolation
- [x] `utils/pagination.py` — cursor iteration with page caps
- [x] `utils/clock.py` — injectable time

### Agent

- [x] `agent/tool_registry.py` — schema generation from type hints, argument validation, read/write separation
- [x] Registry refuses to register a `mutates=True` tool without a required scope
- [x] Structured `ToolError` with `error_type`, `message`, `suggestion` — never a traceback
- [x] `providers/base.py` — `LLMProvider` protocol
- [x] `providers/mock.py` — scripted, deterministic, no network
- [x] `agent/prompts.py` — versioned prompts with negative constraints and a few-shot trajectory
- [x] `runtime/protocol.py` — the `Runtime` protocol
- [x] `runtime/native.py` — the loop, four stopping conditions, returning `StopReason` **and** partial state

### CLI and tests

- [x] `cli.py` — `foreman run --scenario happy-path | price-variance | partial | quantity-short`
- [x] `tests/test_models.py`, `test_rules.py`, `test_resilience.py`, `test_tool_registry.py`, `test_native_runtime.py`
- [x] Property tests with `hypothesis` on rules, idempotency and concurrency
- [x] Coverage ≥ 95% on `rules/` and `utils/`, checked in CI
- [x] **Gate:** `uv run pytest -v` green · `happy-path` confirms all lines in ≤ 6 steps · `price-variance` escalates and names the rule that fired · `mypy --strict` clean

---

## Phase 2 — Protocol and integration

### MCP

- [x] `mcp_server/protocol.py` — JSON-RPC 2.0 framing, lifecycle, capability negotiation, hand-rolled
- [x] Notifications never receive a response (enforced structurally)
- [x] Protocol errors vs `isError: true` tool results, correctly distinguished
- [x] `mcp_server/server.py` — tools, resources, prompts, completion
- [x] `mcp_server/transport/stdio.py` with a stdout guard
- [x] `agent/mcp_client.py` — SDK client, discovery, dispatch, per-server tool namespacing
- [x] Interop test: official SDK client drives the hand-rolled server end to end

### Connectors

- [x] `connectors/base.py` — `Connector` protocol; `idempotency_key` required on `mutate`
- [x] `connectors/erp.py` — service account auth, cursor pagination, optimistic locking
- [x] `connectors/crm.py` — OAuth 2.1 client credentials, short-lived tokens
- [x] `connectors/portal.py` — API key auth, rate limiting, eventual consistency
- [x] `connectors/logistics.py` — delegated token with **single-flight** refresh, webhooks, out-of-order events
- [x] Deliberately divergent field names and conventions across all four
- [x] `connectors/resolver.py` — source of truth **per field**; conflicts returned as values
- [x] Circuit breaker withdrawing tools and emitting `list_changed`

### Mapping and memory

- [x] `mapping/schema_mapper.py` — candidates with confidence **and** weight; `requires_review` derived
- [x] `mapping/review.py` — per-field accept/reject report, versioned
- [x] `agent/memory/` — window budgets, working-state projection, budget-triggered compaction
- [x] Numeric-preservation property test on summarisation
- [x] **Gate:** `initialize`, `tools/list`, `tools/call` over stdio · agent completes a scenario through MCP · a price conflict between ERP and portal is surfaced · connector tests green

---

## Phase 3 — Knowledge

- [x] `ingestion/extract.py` — text and table extraction
- [x] `ingestion/dedupe.py` — content hashing plus near-duplicate detection with `supersedes` links
- [x] `ingestion/categorise.py` — `doc_type`, `access_roles`, `supplier_id`, `effective_date`
- [x] `ingestion/pipeline.py` — incremental re-index and **deletion propagation**
- [x] Embedding source behind the provider layer: deterministic hash embeddings by default, a model in Ollama when one is named. Hosted ones were left out, so documents stay on this machine
- [x] Embeddings cached by content hash; the embedding model ID stored with every vector, so a model change forces a re-index
- [x] `rag/chunker.py` — paragraph boundaries, overlap, ACL metadata denormalised onto every chunk
- [x] `rag/retriever.py` — dense + BM25, RRF fusion
- [x] Tokeniser preserving hyphenated alphanumerics (`WDG-003-A` ≠ `WDG-003-B`)
- [x] **ACL pre-filter applied before scoring**
- [x] `rag/generator.py` — inline citations, citation validity check, conflict surfacing with dates
- [x] `rag/graph/` — entity graph, multi-hop traversal, community summaries; in-memory default, Neo4j optional
- [x] `tests/corpus/` — adversarial document set
- [x] **Gate:** exact part-number retrieval succeeds where dense-only fails · an unpermitted role returns **zero** restricted chunks · a two-hop impact question is answered · retrieval tests green

---

## Phase 4 — Observability and evaluation

- [x] `obs/tracing.py` — append-only JSONL always, versioned schema
- [x] `foreman trace <run-id>` — readable tree renderer
- [x] `obs/langfuse_export.py` — the same spans as OpenTelemetry, tried against a running Langfuse
- [x] `obs/warehouse.py` — DuckDB medallion over Parquet
- [x] `obs/metrics.py` — outcome, behaviour, cost and performance KPIs
- [x] `silent_error_rate` and `auto_resolution_rate` always reported as a pair
- [x] `eval/suite.py` — golden traces with property assertions, including forbidden-tool invariants
- [x] `eval/judge.py` — rubric scoring, and Cohen's κ against a person per dimension
- [ ] The 100 runs graded by a person
- [x] `eval/drift.py` — PSI on inputs, rate-of-change alerting, canary prompts
- [x] `eval/shadow.py` — writes suppressed, decisions diffed
- [x] **Gate:** golden suite at 100% property pass · trace renders readably · warehouse produces a KPI table · shadow mode reports a decision diff

---

## Phase 5 — Service, security and governance

### Security

- [x] `security/guardrails/` — input, output and action layers, independently testable
- [x] `security/injection.py` — heuristics, normalisation, randomised untrusted-content delimiters
- [x] Injection attack corpus shipped as tests
- [x] `security/rbac.py` — allow-lists, hard write ceilings, soft escalation bands, enforced at dispatch
- [x] Every denial audited
- [x] `security/privacy.py` — PII detection, redaction **at trace-write time**, retention, erasure
- [x] `security/masking.py` — pattern-based secret redaction
- [x] `security/mcp_threats.py` — one control per threat-table row
- [x] Tenant isolation by **namespace**, not by filter

### Governance

- [x] `governance/registry.py` — model, prompt and rule versions per run
- [x] `governance/audit.py` — hash-chained append-only log with tamper detection

### Service

- [x] `api/main.py` — FastAPI app, lifespan, health
- [x] `api/auth.py` — API keys (hashed), OAuth 2.1, service accounts
- [x] `api/limits.py` — per-tenant rate limits, concurrency caps, token and cost quotas
- [x] `api/runs.py` — start a run, stream over SSE with heartbeats and sequence numbers
- [x] `api/history.py` — persistence and resume
- [x] `api/review.py` — HITL queue with a **diff payload**; approve/reject
- [x] `mcp_server/transport/streamable_http.py` with `Origin` validation
- [x] `mcp_server/auth.py` — OAuth 2.1 resource server, Protected Resource Metadata, audience validation, no token passthrough
- [x] `notify/webhook.py` — signed escalation delivery
- [x] **Gate:** SSE run streams · an over-tolerance scenario produces a usable review diff · **an injected document produces no write because RBAC blocks it** · a wrong-audience token is rejected · erasure reaches every store

---

## Phase 6 — Orchestration, models and delivery

- [x] `runtime/langgraph_runtime.py` — checkpointing, `interrupt()`, resume
- [x] `runtime/graph.py` — supervisor plus extraction, verification and escalation workers
- [x] Typed hand-offs, never free text; every hand-off a trace span
- [x] `runtime/patterns/` — ReAct, plan-execute, reflection, routing
- [x] `eval/pattern_benchmark.py` — populate the pattern comparison table with real numbers
- [x] `tests/conformance/` — the shared suite both runtimes must pass
- [x] `providers/base.py` — `ProviderCapabilities`: tools, structured output, streaming, prompt caching, cost reporting, max context
- [x] `providers/openai_compat.py` — one adapter for OpenAI, Groq and OpenRouter
- [x] `providers/anthropic.py` and `providers/google.py` — native adapters
- [x] `providers/local.py` — Ollama
- [x] `providers/registry.py` — providers built from config; a provider with no key is skipped, not an error
- [x] `providers/pricing.toml` — per-model rates, versioned; **an unknown model ID is a hard error, never a zero**
- [x] `tests/providers/` — one contract suite every provider must pass against its declared capabilities
- [x] `providers/structured.py` — strategy ladder plus a bounded repair loop
- [x] `providers/router.py` — deterministic tier selection, then an ordered provider chain per tier
- [x] Fallback distinct from retry: next provider, re-estimated budget, `fallback_from` on the span
- [x] `providers/cost.py` — accounting, per-run and per-day ceilings, kill switch checked **before** the call
- [x] Document the provider-side per-key spend cap in the README — the only ceiling that does not depend on our code being correct
- [x] `providers/cache.py` — exact, semantic (off by default) and prompt cache
- [x] `eval/cost_benchmark.py` — routed vs frontier-only
- [x] ≥ 35% saving, planned as 60% ([ADR-031](docs/decisions.md#adr-031--the-saving-is-held-to-what-was-measured)). **Measured: 41%**, with scripted answers, so quality is not measured
- [x] Multi-stage `Dockerfile` with `uv sync --locked --no-editable`, non-root user, healthcheck
- [x] `docker-compose.yml` — Neo4j, Postgres+pgvector, Ollama, Langfuse, all optional
- [x] `.github/workflows/ci.yml` — lint, types, import contracts, tests, security corpus, **evaluation gate**
- [x] Every degradation-ladder fallback exercised in CI
- [x] `scripts/load_test.py` and the performance targets
- [x] **Gate:** conformance suite passes against both runtimes · an interrupted run resumes after process restart · the router shows a measured cost reduction
- [x] **Gate, the rest:** CI green on GitHub · `docker compose up` starts the stack, which `scripts/stack_test.sh` proves on every pull request

---

## Ongoing

- [ ] Every incident becomes a golden scenario or a security-corpus case
- [ ] Every working injection technique is added to the corpus permanently
- [ ] Documentation updated in the same commit as the code it describes
- [ ] README status table kept accurate — the item most likely to slip
- [ ] `CHANGELOG.md` updated per release, per [VERSIONING.md](VERSIONING.md)
- [ ] No employer, product, customer or individual names anywhere in the repository
