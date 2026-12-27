# Tech Stack

> Status: built. Version floors below are minimums; **`uv.lock` is the authoritative record** of what is actually installed.

The complete dependency picture in one place: what is used, which group it lives in, why it was chosen, and what was rejected. [FOREMAN_SPEC.md §7](FOREMAN_SPEC.md#7-tech-stack) carries the summary table; this is the full reference.

## Table of contents

1. [Principles](#1-principles)
2. [At a glance](#2-at-a-glance)
3. [Runtime and packaging](#3-runtime-and-packaging)
4. [Dependency groups](#4-dependency-groups)
5. [The complete pyproject.toml](#5-the-complete-pyprojecttoml)
6. [Layer by layer](#6-layer-by-layer)
7. [Model providers](#7-model-providers)
8. [Optional services](#8-optional-services)
9. [Environment variables](#9-environment-variables)
10. [Version policy](#10-version-policy)
11. [Licence posture](#11-licence-posture)
12. [Supply chain](#12-supply-chain)
13. [Deliberately not in the stack](#13-deliberately-not-in-the-stack)
14. [Install recipes](#14-install-recipes)

---

## 1. Principles

Five rules that decided every row in this document.

| Principle | Consequence |
| --- | --- |
| **Zero-key default** | The base install has no provider SDK, no service client and no network dependency. `uv sync && uv run pytest` passes offline on a clean clone. |
| **Every optional dependency has a tested fallback** | Neo4j → in-memory graph. pgvector → numpy. Langfuse → JSONL. Ollama → mock. A fallback that is never exercised does not work, so CI exercises all of them. |
| **Hand-roll where the mechanism is the lesson** | The MCP server protocol, the agent loop, rank fusion, BM25, retry and idempotency are ours. See [decisions.md](decisions.md). |
| **Borrow where rebuilding teaches nothing** | Durable execution, JSON-RPC clients, HTTP, validation, analytics. |
| **One tool per job** | One packager, one linter, one formatter, one type checker, one test runner. Overlapping tools produce arguments, not quality. |

The base install is **four packages** — Pydantic, pydantic-settings, httpx and Typer. That is not minimalism for its own sake — it is what makes "clone it and read the rules engine" a thirty-second operation.

---

## 2. At a glance

| Layer | Choice | Group |
| --- | --- | --- |
| Language | Python 3.12 | — |
| Packaging | uv | — |
| Validation | Pydantic v2, pydantic-settings | base |
| HTTP | httpx | base |
| CLI | Typer | base |
| Service | FastAPI, Uvicorn, sse-starlette, PyJWT | `api` |
| Agent orchestration | LangGraph | `graph` |
| Protocol | MCP Python SDK (client), hand-rolled server, PyJWT | `mcp` |
| Model providers | openai, anthropic, google-genai, ollama | `models` |
| Retrieval | numpy, pypdf, pdfplumber; BM25 is our own | `rag` |
| Graph | neo4j driver | `graph` |
| Vector store | pgvector, psycopg | `pgvector` |
| Analytics | DuckDB, PyArrow | `obs` |
| Tracing | OpenTelemetry SDK, and Langfuse for scores | `obs` |
| Testing | pytest, pytest-asyncio, hypothesis, pytest-cov | `dev` |
| Quality | ruff, mypy, import-linter, pre-commit | `dev` |
| Container | Docker multi-stage, docker compose | — |
| CI | GitHub Actions | — |

---

## 3. Runtime and packaging

### Python 3.12

| Feature | Used for |
| --- | --- |
| `X \| None` union syntax | Every signature in the codebase |
| `match` statements | Error classification, `StopReason` dispatch |
| `typing.Protocol` | `Runtime`, `LLMProvider`, `Connector`, `AuthStrategy` |
| Generics on `Resolved[T]` | Source-of-truth resolution results |
| `tomllib` in the standard library | Reading `pricing.toml` and policy tables with no dependency |
| `asyncio.TaskGroup` | Structured concurrency in `bounded_gather` |

3.12 rather than 3.13 for dependency availability, and not below 3.12 because `TaskGroup` and the typing improvements are essential here.

### uv

One tool for the virtual environment, resolution, locking, installing and running.

| Capability | Why it matters here |
| --- | --- |
| `uv.lock`, committed | Reproducible installs; CI asserts freshness with `--locked` |
| Dependency groups | The base install stays at four packages |
| Resolution speed | Keeps the aim of a CI gate under five minutes within reach, which is the threshold at which people wait for it rather than merge around it |
| `uv run` | No activation step in any documented command |
| `uv python install` | Pins the interpreter as well as the packages |

Rationale and rejected alternatives: [ADR-009](decisions.md#adr-009--uv-for-packaging).

---

## 4. Dependency groups

Groups compose. Install only what the task needs.

| Group | Packages | Install |
| --- | --- | --- |
| *(base)* | pydantic, pydantic-settings, httpx, typer | `uv sync --no-default-groups` |
| `dev` | pytest, pytest-asyncio, pytest-cov, hypothesis, ruff, mypy, import-linter, pre-commit | `uv sync` *(default)* |
| `api` | fastapi, uvicorn[standard], sse-starlette, pyjwt[crypto] | `uv sync --group api` |
| `mcp` | mcp[cli], pyjwt[crypto] | `uv sync --group mcp` |
| `graph` | langgraph, langgraph-checkpoint-sqlite, neo4j | `uv sync --group graph` |
| `models` | openai, anthropic, google-genai, ollama | `uv sync --group models` |
| `rag` | numpy, pypdf, pdfplumber | `uv sync --group rag` |
| `pgvector` | psycopg[binary], pgvector | `uv sync --group pgvector` |
| `obs` | opentelemetry-sdk, opentelemetry-exporter-otlp, langfuse, duckdb, pyarrow | `uv sync --group obs` |
| `all` | everything above | `uv sync --all-groups` |

`dev` is a default group, so a bare `uv sync` gives a working test environment: tests that need another group are skipped, and the rules, the agent loop and the golden suite need none. `uv sync --all-groups` runs everything. `tests/test_dependencies.py` fails when this table and `pyproject.toml` disagree.

---

## 5. The complete pyproject.toml

The file itself is [pyproject.toml](../pyproject.toml), and it is not copied here: a copy drifts within a week. What is worth knowing about it:

| Part | What it settles |
| --- | --- |
| `[project]` | Four dependencies, and the `foreman` command |
| `[dependency-groups]` | Everything in §4 |
| `[tool.uv]` | `dev` is the default group |
| `[tool.ruff]` | 100 columns; Python in Markdown is left alone |
| `[tool.mypy]` | Strict |
| `[tool.pytest.ini_options]` | Async tests need no decorator |
| `[tool.importlinter]` | The architecture, in three contracts |

The contracts are the mechanism behind [architecture.md §3](architecture.md#3-structural-invariants) — the structural invariants are enforced by CI, not by discipline:

1. `rules/` and `models/` import nothing above them.
2. `agent/`, `utils/` and `core/` never import `rules/`. Only the runtime combines rules and providers.
3. The layers, from the command line down to `core/`. A higher one may import a lower one and never the other way.

---

## 6. Layer by layer

### 6.1 Base — always installed

| Package | Role | Why this one |
| --- | --- | --- |
| **pydantic** | Runtime validation of every model output, connector payload and tool argument | The boundary that makes "model output is untrusted input" enforceable rather than aspirational. v2's Rust core makes validation cheap enough to do everywhere. |
| **pydantic-settings** | Configuration from environment, `SecretStr` for credentials | Secrets that do not appear in a repr, a log or a traceback |
| **httpx** | Async HTTP for every connector and provider | Async-first, per-request timeouts, connection pooling, and a transport layer that retry and rate-limit hooks can wrap |
| **typer** | CLI for scenarios, traces, evaluation and diagnostics | Type hints become the argument parser; the CLI stays in step with the code |

*Rejected:* `requests` (sync only — see [scalability.md §1](scalability.md#1-sync-and-async)); `dataclasses` (no runtime validation); `argparse` and `click` directly (Typer is Click with the types done for you); `python-dotenv` alone (pydantic-settings covers it and validates).

### 6.2 Service — `api`

| Package | Role |
| --- | --- |
| **fastapi** | Routing, dependency injection, OpenAPI, request validation via the Pydantic models already defined |
| **uvicorn[standard]** | ASGI server; `standard` adds uvloop and httptools |
| **sse-starlette** | Server-sent events for run streaming |
| **pyjwt[crypto]** | Checking the signature, issuer, audience and expiry of access tokens. Also in `mcp`, for the same reason. Chosen over Authlib and python-jose: it does this one thing, and Foreman issues no tokens |

*Rejected:*

- **Flask, Django** — built for synchronous code; async was added later.
- **Starlette on its own** — FastAPI's validation and OpenAPI support are the reason to use it.
- **WebSockets** — streaming run events only goes one way, which is what SSE does, and SSE passes through proxies more reliably.

### 6.3 Agent orchestration — `graph`

| Package | Role |
| --- | --- |
| **langgraph** | The second runtime: state graph, checkpointing, `interrupt()` / `Command(resume=...)`, subgraphs, supervisor topologies |
| **langgraph-checkpoint-sqlite** | Checkpoint persistence with no server |

The native runtime depends on **none** of this — it needs only Pydantic, and it is the default. That is deliberate: there is an agent loop with no orchestration dependency at all. Reasoning: [ADR-002](decisions.md#adr-002--two-runtimes-behind-one-protocol).

*Rejected:*

- **Full LangChain** — LangGraph is used directly; the chain abstractions layered on top are not needed.
- **CrewAI, AutoGen** — role-play abstractions that give too little control over the loop.
- **Temporal** — the right answer at real scale, but far too much to operate here.

### 6.4 Protocol — `mcp`

| Package | Role |
| --- | --- |
| **mcp[cli]** | The official SDK, used for the **client** side and for interop testing. The `cli` extra provides `mcp dev`, which runs a server under the MCP Inspector. |

The **server** is hand-rolled over JSON-RPC 2.0 — the wire format is the subject. The SDK client driving the hand-rolled server end to end is the test that proves the implementation is real: [ADR-003](decisions.md#adr-003--hand-rolled-mcp-server-sdk-client).

### 6.5 Model providers — `models`

| Package | Serves |
| --- | --- |
| **openai** | OpenAI, and — pointed at a different `base_url` — Groq and OpenRouter |
| **anthropic** | Native Messages API |
| **google-genai** | Native Gemini API (`from google import genai`) |
| **ollama** | Native local endpoint, for answers and embeddings |

One SDK covers three backends because they share a wire format. Full reasoning: [models.md §3](models.md#3-the-provider-catalogue) and [ADR-017](decisions.md#adr-017--one-compatibility-adapter-plus-native-adapters-where-they-pay).

**Token estimation.** The budget guard must estimate cost *before* a call, which needs an input token count before the provider reports one. Foreman uses a character-based approximation with a safety margin rather than adding a tokeniser dependency — over-estimating is safe, since the consequence is a slightly conservative ceiling. Exact counts come from the response and are what gets recorded.

### 6.6 Retrieval — `rag`

| Package | Role |
| --- | --- |
| **numpy** | Dense vectors and cosine similarity |
| **pypdf** | PDF text extraction |
| **pdfplumber** | PDF **table** extraction — a price list flattened into prose loses the row/column relationship that made it useful |

**BM25** has no package. It is our own, because it must count words over what the caller may see and nothing else ([ADR-018](decisions.md#adr-018--our-own-bm25-over-what-the-caller-may-see)).

**Embeddings** come from the provider layer, not from a separate dependency. The default is a fixed hash of letter groups, so search tests give the same answer every time, offline. `FOREMAN_EMBEDDING_MODEL` names a local model in Ollama to use instead. No hosted embedding is used, so documents stay on this machine. Embeddings are cached by content hash and are permanently valid for a given model, so switching embedding models means a full re-index — which is why the model identifier is stored alongside every vector.

*Rejected:*

- **rank-bm25** — it weighs words over the whole collection, which lets a hidden document change a ranking.
- **LlamaIndex, LangChain retrievers** — writing the hybrid search in fifty lines is the point ([ADR-004](decisions.md#adr-004--hybrid-retrieval-instead-of-a-vector-database)).
- **sentence-transformers** — pulls in PyTorch, hundreds of megabytes, for something the provider layer already does.
- **A managed vector database** — the interface is there; pgvector is the drop-in replacement.

### 6.7 Data and analytics — `obs`, `pgvector`

| Package | Role |
| --- | --- |
| **duckdb** | The medallion warehouse. No server, reads Parquet directly, and SQL over trace data is how KPIs are computed. |
| **pyarrow** | Parquet read and write |
| **psycopg[binary]** + **pgvector** | Persistent vector index when the in-memory one is outgrown |
| **neo4j** | Cypher traversal for GraphRAG; in-memory graph is the default |

The run store is **SQLite via the standard library**, and there is no other. A Postgres one is what a second process would need first ([scalability.md §8](scalability.md#8-scaling-out)). No ORM: the schema is small, the queries are explicit, and an ORM here would be indirection without payoff.

*Rejected:*

- **pandas** — DuckDB does the aggregation in SQL, and PyArrow moves the data.
- **SQLAlchemy, Alembic** — postponed rather than rejected. They arrive if the database schema ever justifies them.
- **A hosted warehouse** — nothing here comes close to that much data.

### 6.8 Observability — `obs`

| Package | Role |
| --- | --- |
| **opentelemetry-sdk** | Span creation in a standard format, so no single backend is essential |
| **opentelemetry-exporter-otlp** | Export to any OTLP collector |
| **langfuse** | Attaches scores to traces. The traces themselves go there over OTLP ([ADR-020](decisions.md#adr-020--traces-leave-as-otlp-not-through-the-langfuse-sdk)). Self-hosted via compose, so the zero-budget constraint holds. |

The **JSONL sink is in the base package**, not this group. Tracing must work with nothing installed, because a dropped trace is never acceptable — see [observability.md §3](observability.md#3-opentelemetry-and-langfuse).

### 6.9 Testing and quality — `dev`

| Package | Role |
| --- | --- |
| **pytest** | Test runner |
| **pytest-asyncio** | `asyncio_mode = "auto"`, so async tests need no decorator |
| **pytest-cov** | Coverage, gated at ≥ 95% on `rules/` and `utils/` |
| **hypothesis** | Property-based testing — the layer that finds the tolerance band with a gap at exactly 3.0% |
| **ruff** | Lint **and** format, replacing flake8, isort, black and several plugins |
| **mypy** | `--strict`, enforced in CI |
| **import-linter** | Enforces the architectural layering contracts in §5 |
| **pre-commit** | Runs the fast checks and the secret scan before each commit |

*Rejected:*

- **black + isort + flake8** — ruff replaces all three and is far faster.
- **pyright** — mypy's strict mode is enough, and its plugins suit this project better.
- **tox, nox** — uv's dependency groups plus the CI matrix already cover this.
- **`unittest`** — pytest's fixtures and parametrisation are what make the shared test suites possible.

---

## 7. Model providers

| Provider | Package | Base URL | Env var | Tier |
| --- | --- | --- | --- | --- |
| Mock | — | — | — | MOCK |
| Ollama | `ollama` | `http://localhost:11434` | — | SMALL |
| Groq | `openai` | `https://api.groq.com/openai/v1` | `FOREMAN_GROQ_API_KEY` | SMALL |
| OpenRouter | `openai` | `https://openrouter.ai/api/v1` | `FOREMAN_OPENROUTER_API_KEY` | SMALL or LARGE |
| OpenAI | `openai` | default | `FOREMAN_OPENAI_API_KEY` | LARGE |
| Anthropic | `anthropic` | default | `FOREMAN_ANTHROPIC_API_KEY` | LARGE |
| Google | `google-genai` | default | `FOREMAN_GOOGLE_API_KEY` | LARGE |

The tier column is where each one is usual. Any of them can serve either tier, and the names in the settings decide.

**A provider with no key present is skipped, not an error.** That is what makes the default configuration resolve to the mock on a clean clone with no `.env`. Selection, chains and fallback: [models.md §4](models.md#4-routing-and-provider-selection).

---

## 8. Optional services

All via `docker compose`, all with a tested in-process fallback.

| Service | Image | Enables | Fallback |
| --- | --- | --- | --- |
| Ollama | `ollama/ollama` | Local inference and embeddings | Mock provider |
| Neo4j | `neo4j:5.26-community` | Cypher traversal | In-memory graph |
| Postgres + pgvector | `pgvector/pgvector:0.8.7-pg17` | The document index | SQLite, with numpy |
| Langfuse | `langfuse/langfuse:4`, and the Postgres, ClickHouse, Redis and MinIO it needs | Trace UI, scores | JSONL traces plus the CLI viewer |

None is required for `uv run pytest` to pass.

---

## 9. Environment variables

All prefixed `FOREMAN_`, the provider keys too. A key that is already in your shell for another program is therefore never used, or billed, by accident. These are the main ones; the full list is in `.env.example`, and none is required.

| Variable | Default | Purpose |
| --- | --- | --- |
| `FOREMAN_ENV` | `dev` | Environment profile |
| `FOREMAN_TIER_SMALL` | `["mock"]` | Provider chain for the SMALL tier |
| `FOREMAN_TIER_LARGE` | `["mock"]` | Provider chain for the LARGE tier |
| `FOREMAN_RUNTIME` | `native` | `native` or `langgraph` |
| `FOREMAN_PATTERN` | `react` | `react`, `plan_execute`, `reflect` or `route` |
| `FOREMAN_MAX_COST_PER_RUN_CENTS` | `10` | Per-run budget ceiling |
| `FOREMAN_MAX_COST_PER_DAY_CENTS` | `100` | Daily ceiling |
| `FOREMAN_KILL_SWITCH` | `false` | Stops every model, the local one too. `foreman hosted disable` stops only the hosted ones |
| `FOREMAN_ENABLE_GRAPH_STORE` | `false` | Neo4j instead of in-memory |
| `FOREMAN_ENABLE_PGVECTOR` | `false` | pgvector instead of numpy |
| `FOREMAN_ENABLE_LANGFUSE` | `false` | Langfuse export in addition to JSONL |
| `FOREMAN_OLLAMA_BASE_URL` | `http://localhost:11434` | Local endpoint |
| `FOREMAN_OPENAI_API_KEY` … `FOREMAN_GOOGLE_API_KEY` | unset | Provider credentials; absent means that provider is skipped |

---

## 10. Version policy

| Rule | Reason |
| --- | --- |
| Floors in `pyproject.toml`, exact pins in `uv.lock` | Installs are reproducible without over-constraining the resolver |
| `uv.lock` committed; CI runs `uv sync --locked` | A stale lockfile fails the build instead of silently resolving something else |
| Dependency updates are their own commit | A bump is never buried in a feature diff |
| Monthly update cadence, plus immediate security patches | Predictable, and small enough to review |
| **Model IDs pinned exactly, never aliases** | An alias that moves is a change to the system nobody made — the canary check in [evaluation.md §7](evaluation.md#7-drift-detection) exists because of this |

Pinning the model version causes the most trouble, and it is not something a package manager can fix: `uv.lock` cannot protect you from a provider repointing an alias.

---

## 11. Licence posture

Foreman is MIT. Dependencies are permissive — MIT, BSD, Apache-2.0 and the like — with the exceptions below. `tests/test_dependencies.py` reads the licence of every installed package and fails on any other copyleft one.

| Exception | Licence | Why it is acceptable |
| --- | --- | --- |
| **psycopg** | LGPL-3.0 | Used as a separate, unmodified library, and only in the optional `pgvector` group. The container image contains it, with its licence text. Somebody who cannot accept that leaves the group out |
| certifi, meteorjson, pathspec, hypothesis | MPL-2.0 | Covers changes to their own files, and there are none. The last two are development tools |
| **Neo4j Community** | GPLv3 | A **service reached over the network** via the Apache-2.0 Python driver — no linking, no derivative work. Optional in any case |

Model weights are not redistributed. Ollama models carry their own licences, which the user accepts on pull.

---

## 12. Supply chain

| Control | Mechanism |
| --- | --- |
| Reproducible installs | `uv.lock` with hashes; CI asserts freshness |
| Vulnerability scanning | `uv audit` in CI, blocking on any known vulnerability. One is let through until it has a fix: it is in a part of Pillow that nothing here calls |
| Automated updates | Dependabot, grouped, reviewed like any other change |
| Secret scanning | gitleaks, before each commit and in CI |
| Container provenance | Pinned base image digests; non-root user; multi-stage so build tooling never ships |
| Minimal attack surface | Four base packages; each group is an explicit decision to add surface |
| Pinned CI actions | GitHub Actions pinned by commit SHA, not by tag. A test checks it |

The last row matters more than it looks: a mutable tag on a third-party action is arbitrary code execution in your CI, retroactively.

---

## 13. Deliberately not in the stack

Each considered and declined for a stated reason. Fuller treatment in [ADR-016](decisions.md#adr-016--what-was-deliberately-left-out).

| Not used | Instead | Why |
| --- | --- | --- |
| LangChain (full framework) | LangGraph directly | The chain abstractions add indirection over things this project does explicitly |
| LlamaIndex | Hand-rolled hybrid retrieval | Rank fusion in fifty lines is the lesson |
| LiteLLM | Own provider adapters | Hides the capability differences the router needs to see — [ADR-017](decisions.md#adr-017--one-compatibility-adapter-plus-native-adapters-where-they-pay) |
| Pinecone / Weaviate / Qdrant / Chroma | numpy, then pgvector | Interface exists; a managed service would hide why hybrid retrieval is necessary |
| sentence-transformers | Provider embeddings | Avoids a PyTorch-sized dependency for something already available |
| Celery / RQ / Arq | `asyncio` queues | Matches the scale; the swap is documented in [scalability.md §8](scalability.md#8-scaling-out) |
| Redis | In-process state | Named as the scale-out swap for rate limiting and checkpoints, not a default |
| Airflow / Prefect / Dagster | The agent, and commands | The agent *is* the orchestrator; ingestion is a command |
| SQLAlchemy / Alembic | Explicit SQL | Small schema; deferred rather than rejected |
| pandas | DuckDB + PyArrow | Aggregation belongs in SQL |
| Poetry / pip-tools / PDM | uv | [ADR-009](decisions.md#adr-009--uv-for-packaging) |
| black / isort / flake8 | ruff | One tool, one config, far faster |
| Streamlit / Gradio / React | An API with a diff payload | A front end would be the largest component and would demonstrate nothing about applied AI engineering |
| Kubernetes / Helm | One container, one compose file | Writing manifests for a cluster that does not exist is pointless |
| Prometheus / Grafana | DuckDB + Langfuse | The metrics are LLM-shaped; a time-series stack would be a second system |

---

## 14. Install recipes

| I want to… | Command |
| --- | --- |
| Read the code and run the tests | `uv sync && uv run pytest` |
| Run a CLI scenario | `uv sync && uv run foreman run --scenario happy-path` |
| Work on retrieval | `uv sync --group rag` |
| Run the MCP server | `uv sync --group mcp && uv run python -m foreman.mcp_server` |
| Serve the API | `uv sync --group api && uv run foreman serve` |
| Use the LangGraph runtime | `uv sync --group graph`, set `FOREMAN_RUNTIME=langgraph` |
| Call a real model | `uv sync --group models`, then the settings in [models.md](models.md) §4 |
| See traces and KPIs | `uv sync --group obs` |
| Everything | `uv sync --all-groups && docker compose up -d` |
| Reproduce CI exactly | `uv sync --locked --all-groups` |

**Set a hard spend cap on any provider key before you use it.** It is the only budget control that does not depend on this code being correct — [models.md §6](models.md#6-cost-accounting-and-budget-control).
