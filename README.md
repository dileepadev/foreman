# Foreman

**An enterprise agent platform that shows its work.**

Foreman handles a real business process — checking supplier order confirmations, matching them against orders and invoices, and escalating the ones a human needs to look at — using AI agents. It takes the boring parts seriously:

- Business rules live in code, not in prompts.
- A write cannot happen twice, even if the network fails halfway.
- Search respects the permissions of the person asking.
- Every step is recorded.
- A human approves anything that cannot be undone.

> [!IMPORTANT]
> **Current status: all six phases are built, and `v0.1.0` has not been released.** Two promises are still open: the scored judge has not been checked against people, so its scores decide nothing, and routing between small and large models saves 41% where the target was 60%. See [Status](#status).

---

## The idea behind it

Most AI agent demos get the balance backwards.

In real enterprise automation, about **80% of the work is ordinary software engineering** — business rules, validation, talking to other systems, keeping an audit trail. Only about **20% needs an AI model**, and that part is reading messy documents, handling unclear cases, and matching names that are not written the same way.

Foreman is built that way round. Every part of the system is either **deterministic** (it follows fixed rules and always gives the same answer) or **model-driven** (it asks an AI model). Never both at once, and the folder structure makes clear which is which.

What that means in practice:

- Checking whether a price is within 3% of the agreed price is subtraction. A model should not be doing it.
- A spending limit is a rule in version control, not a sentence in a prompt.
- Permission checks, spending caps and duplicate-write protection all run in code, at the moment the action happens. So they still work even if the model has been tricked into asking for something it should not.

---

## The problem it solves

A buyer sends a purchase order. The supplier replies with a confirmation — a PDF, an email, or a record in a web portal — and it may not match the order. The price might be different. The quantity might be lower. The delivery date might have slipped.

Somebody has to decide, thousands of times a month, whether each difference is acceptable.

It is a good problem for an AI agent precisely because it is unexciting:

- The incoming documents really are messy, so a model is genuinely useful.
- The decision itself really is a rule, so it belongs in code.
- The writes cannot be undone, so safety matters.
- The truth is spread across four systems that disagree with each other.

---

## What it demonstrates

| Area | Capability |
| --- | --- |
| **Agent engineering** | An agent loop written from scratch, with four conditions that stop it running forever · four agent designs: ReAct, plan-then-execute, reflection, routing · five ways to arrange work: chain, route, parallel, supervisor, evaluator-optimiser · one agent by default, with a written explanation of when more than one is worth it |
| **Memory** | Four kinds of memory — what the model sees now, what the run has worked out so far, what was looked up, and what happened in past runs — plus a way to shrink them when they get too big |
| **Protocol** | The full Model Context Protocol surface — tools, resources, prompts, completion, sampling, roots, elicitation, tasks — over two transports, with OAuth 2.1 login |
| **Integration** | Fake ERP, CRM, procurement and logistics systems · four ways to authenticate · deciding which system is right about which field · writes that cannot happen twice · retries, backoff and circuit breakers |
| **Knowledge** | Two search methods combined, so exact part numbers are not lost · permission filtering applied before ranking, not after · answers with citations, and disagreements shown rather than hidden · a knowledge graph for questions that need several hops |
| **Models** | One interface over a fake model, a local model, and five hosted providers — OpenAI, Anthropic, Google, Groq, OpenRouter · each declares what it can do · a fallback list per job · output checked against a schema, with a repair step · spending caps that stop the run before the money is spent |
| **Security** | Guardrails at three points · a collection of real prompt-injection attacks kept as tests · permission and spending limits enforced in code · tenants kept apart · personal data removed from logs, with deletion that is tested |
| **Operations** | OpenTelemetry tracing exported to Langfuse · a small analytics warehouse in DuckDB · recorded test runs, a scored judge, drift detection and a shadow mode · tests that block a merge if quality drops |

Every row maps to one folder and one detailed document in the [capability coverage map](docs/FOREMAN_SPEC.md#2-capability-coverage-map).

---

## Architecture

```mermaid
flowchart TB
    SVC["SERVICE<br/>FastAPI · auth · SSE streaming · HITL review"]
    ORC["ORCHESTRATION<br/>native runtime and graph runtime behind one protocol<br/>tool registry · memory tiers · guardrails"]
    DET["DETERMINISTIC CORE — roughly 80%<br/>rules · domain models · mapping<br/>retry · idempotency"]
    MOD["MODEL LAYER — roughly 20%<br/>routing · local SLM · frontier<br/>structured output · cost"]
    CAP["CAPABILITY<br/>MCP server and client · hybrid and graph retrieval<br/>security and governance"]
    CON["CONNECTORS<br/>mock ERP · CRM · procurement portal · logistics"]
    OBS["OBSERVABILITY<br/>tracing · warehouse · metrics · evaluation"]

    SVC --> ORC
    ORC --> DET
    ORC --> MOD
    DET --> CAP
    MOD --> CAP
    CAP --> CON
    OBS -. spans every layer .-> ORC
```

Reading the diagram from the top: a request arrives at the **service** layer, which passes it to the **orchestration** layer. That layer runs the agent loop, and draws on two separate things — the **deterministic core** for anything rule-based, and the **model layer** for anything that needs an AI model. Both then use the **capability** layer for search, protocol and security work, which in turn talks to the outside world through **connectors**. **Observability** records what happened at every level.

Full explanation: [docs/architecture.md](docs/architecture.md).

---

## Design decisions worth reading

| Decision | Short version |
| --- | --- |
| [Business rules are code, not prompts](docs/decisions.md#adr-001--business-rules-are-code-not-prompts) | A rule written in a prompt is followed *most* of the time, which is the worst kind of reliability. You also cannot unit test it, and an auditor will not accept it |
| [Two runtimes behind one protocol](docs/decisions.md#adr-002--two-runtimes-behind-one-protocol) | Write the agent loop by hand, because that is the part worth understanding. Use LangGraph for pausing and resuming runs, because rebuilding that badly teaches nothing |
| [Permission filtering before ranking](docs/decisions.md#adr-005--acl-filtering-before-scoring) | Telling a model to ignore a document it has already been shown is not access control |
| [One agent is the default](docs/decisions.md#adr-006--single-agent-is-the-default) | Each extra agent adds a hand-off, more delay, and a new way to fail |
| [Silent mistakes matter more than noisy ones](docs/decisions.md#adr-012--silent-errors-outrank-visible-ones) | Escalating too often is irritating, and you can tune it. Confirming something wrong and telling nobody is an incident |
| [What was deliberately left out](docs/decisions.md#adr-016--what-was-deliberately-left-out) | Ten things turned down, each with the reason |

---

## Tech stack

**Python 3.12** · **uv** · **Pydantic v2** · **FastAPI** · **LangGraph** · **httpx** · **Typer** · **JSON-RPC 2.0** · **numpy, with BM25 written here** · **DuckDB + Parquet** · **OpenTelemetry + Langfuse** · **pytest + hypothesis** · **ruff + mypy** · **Docker** · **GitHub Actions**

Full list with the reason for each choice: **[docs/tech-stack.md](docs/tech-stack.md)**.

Model providers, all optional and chosen in a config file: **Ollama** (runs on your own machine) · **OpenAI** · **Anthropic** · **Google** · **Groq** · **OpenRouter**.

Optional services, each with a working substitute built in: **Ollama**, **Neo4j**, **pgvector**, **Langfuse**.

> **Everything important runs with no API keys and no external services.** A scripted model and storage that needs no server mean that the scenarios and the tests run on a fresh clone with no internet. Anyone looking at this repository can run it straight away, which matters more than depth they will never get to.

---

## Quick start

You need [uv](https://docs.astral.sh/uv/getting-started/installation/). Nothing below needs an API key.

```bash
git clone https://github.com/dileepadev/foreman.git
cd foreman
uv sync                                         # four packages, and the development tools

uv run foreman run --scenario happy-path        # confirms every line
uv run foreman run --scenario price-variance    # escalates, and names the rule that fired
uv run foreman trace <run-id>                   # what it did, step by step
uv run foreman reviews                          # what is waiting for a person
uv run foreman eval                             # the twelve recorded scenarios
```

The whole test suite needs the optional packages as well:

```bash
uv sync --all-groups
uv run pytest
```

### As a service

```bash
uv run foreman serve                            # http://127.0.0.1:8000/docs
```

Or in a container, where every caller needs a key:

```bash
docker compose up --build --detach foreman
docker compose exec foreman foreman keys create my-laptop --role buyer
```

`docker compose up` without a name also starts Postgres, Neo4j, Ollama and Langfuse. Each one is off until you switch it on in the settings: see [.env.example](.env.example) and [docs/operations.md](docs/operations.md).

### With a real model

A model on your own machine costs nothing:

```bash
ollama pull qwen3:4b-instruct
export FOREMAN_TIER_SMALL='["ollama"]' FOREMAN_TIER_LARGE='["ollama"]'
uv run foreman run --scenario happy-path
```

With this model all twelve scenarios pass. A run takes between half a minute and four minutes on a laptop with a small GPU, because the model is slow and not because Foreman is. `foreman eval --live` repeats the measurement.

> [!WARNING]
> **Before you add a key for a paid provider, set a spending limit on that key at the vendor.** Foreman stops a run at 10 cents and a day at one dollar, and it checks before each call and not after. But those limits are code in this repository, and code can be wrong. The vendor's limit is the only one that holds even then.

---

## What was measured

On one machine with 8 cores, on 27 December 2026, with a scripted model unless the table says otherwise. Repeat it with the command shown.

| | Result | Command |
| --- | --- | --- |
| Recorded scenarios | 12 of 12 pass, with no silent mistakes | `foreman eval` |
| The same with a real, free model | 12 of 12 pass with `qwen3:4b-instruct` on a laptop. Each was run once | `foreman eval --live` |
| How well that model reads | All 139 fields of ten awkward, invented documents, and nothing wrong passed as sure | `foreman bench reading` |
| Runs at once | 20 at once take 1.1 times as long as one alone, with a model that needs 2 seconds. On battery, at half the clock speed, 1.3 times | `python scripts/load_test.py` |
| Speed | 34 runs a second, with a model that answers at once | the same |
| Every answer from the ERP lost | Nothing written twice, and a person is told which lines may already be written | the same |
| Four agent designs | All reach the right outcome. Planning first uses 30% fewer tokens than ReAct, and checking the work uses 28% more | `foreman bench patterns` |
| Small and large models together | **41% cheaper than the large model alone. The target of 60% is missed.** | `foreman bench cost` |

The saving is smaller than planned because the scenarios are mostly the difficult cases, and those are the ones that need the large model. The number is reported as it is. [docs/models.md](docs/models.md) says more.

---

## Status

Phases ran in order because each one needs the last. Each ends with a checkpoint that either passes or does not.

| Phase | Scope | Status |
| --- | --- | --- |
| — | Specification and documentation | ✅ Complete |
| 0 | Project setup — uv, error types, configuration | ✅ Complete |
| 1 | Business rules and the agent loop | ✅ Complete |
| 2 | MCP protocol and the four connectors | ✅ Complete |
| 3 | Document loading, search, knowledge graph | ✅ Complete |
| 4 | Tracing, analytics, testing | 🟡 Built. The judge is advisory until 100 runs are graded by a person |
| 5 | API, security, privacy, governance | ✅ Complete |
| 6 | Second runtime, multi-agent, model routing, deployment | 🟡 Built. The 60% cost target is missed |

### What has not been tried

- **Hosted models.** The five hosted providers are tested against recorded wire formats, not against the vendors. Only Ollama has been run for real.
- **The release workflow.** Nothing has been released. The checks before it run on every pull request, and they start every service in the compose file.

Detailed checklists: [TODO.md](TODO.md). What each phase contains and how it is checked: [docs/FOREMAN_SPEC.md](docs/FOREMAN_SPEC.md#10-build-plan).

---

## Documentation

| | |
| --- | --- |
| [**Specification**](docs/FOREMAN_SPEC.md) | Scope, coverage map, architecture, stack, targets, build plan |
| [Architecture](docs/architecture.md) | Layers, rules that must not be broken, what happens during a run, how it fails |
| [Process decomposition](docs/process-decomposition.md) | Turning a business process into decision tables and an agent |
| [Agent architecture](docs/agent-architecture.md) | The runtime interface, agent designs, ways to arrange work |
| [Memory](docs/memory.md) | The four kinds of memory, and how to shrink them |
| [MCP](docs/mcp.md) | The full protocol, transports, login, and the attacks to defend against |
| [Integration](docs/integration.md) | Connectors, authentication, safe writes, handling failure |
| [Retrieval](docs/retrieval.md) | Loading documents, search, knowledge graph |
| [Models](docs/models.md) | Choosing a model per step, structured output, controlling cost |
| [Tech stack](docs/tech-stack.md) | Every dependency, why it was picked, what was turned down |
| [Security](docs/security.md) | Guardrails, permissions, prompt injection, privacy, governance |
| [Observability](docs/observability.md) | Traces, analytics, metrics, silent mistakes |
| [Evaluation](docs/evaluation.md) | Recorded test runs, judges, shadow mode, blocking bad merges |
| [Scalability](docs/scalability.md) | Waiting vs doing, limits, caching |
| [Operations](docs/operations.md) | uv, Docker, CI/CD, releases, long-term upkeep |
| [Runbook](docs/runbook.md) | What to do when something breaks |
| [Decisions](docs/decisions.md) | The decision log |
| [Glossary](docs/glossary.md) | What the words mean |

Full index: [docs/README.md](docs/README.md).

---

## Scope

Foreman is a **reference implementation built to professional standards**. It is not a live production system. There is no real customer data, no uptime promise, nobody on call, and the connectors are realistic fakes rather than real vendor integrations. The engineering is production quality; the operational promises are not.

What it deliberately is not, and why: [docs/FOREMAN_SPEC.md §1](docs/FOREMAN_SPEC.md#1-scope-and-non-goals).

---

## Contributing

Contributions are welcome. Please read:

- [CONTRIBUTING.md](CONTRIBUTING.md) — how to contribute
- [BRANCH_NAMING_GUIDELINES.md](BRANCH_NAMING_GUIDELINES.md) — branch naming
- [COMMIT_MESSAGE_GUIDELINES.md](COMMIT_MESSAGE_GUIDELINES.md) — commit format
- [PULL_REQUEST_GUIDELINES.md](PULL_REQUEST_GUIDELINES.md) — pull requests
- [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) — expected conduct
- [SECURITY.md](SECURITY.md) — reporting vulnerabilities

Working on this with an AI coding agent? Start at [AGENTS.md](AGENTS.md), which follows the [agents.md](https://agents.md/) standard.

---

## License

[MIT](LICENSE) © [dileepadev](https://github.com/dileepadev)
