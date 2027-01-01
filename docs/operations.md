# Development and Operations

> Status: built. Every pull request runs the checks on GitHub, and one job starts the whole compose file and looks for what Foreman wrote there. A version tag publishes, and nothing else does.

How the project is built, packaged, tested, shipped and maintained. Aimed at someone cloning the repository for the first time and at whoever has to keep it running afterwards.

## Table of contents

1. [Local development](#1-local-development)
2. [Dependency management with uv](#2-dependency-management-with-uv)
3. [Configuration](#3-configuration)
4. [Optional services](#4-optional-services)
5. [Containers](#5-containers)
6. [CI/CD](#6-cicd)
7. [Environments](#7-environments)
8. [Release](#8-release)
9. [Sustaining engineering](#9-sustaining-engineering)

---

## 1. Local development

```bash
git clone https://github.com/dileepadev/foreman.git
cd foreman
uv sync                    # creates .venv, installs from uv.lock
uv run pytest              # green, no API key, no network
uv run foreman run --scenario happy-path
```

**Under a minute from clone to a passing test suite, with no credentials.** This is a hard constraint, not an aspiration. Anyone evaluating the repository runs the tests before reading the code, and a setup that requires an API key loses most of those readers before they see anything.

### Everyday commands

| Command | Purpose |
| --- | --- |
| `uv sync` | Install exactly what the lockfile says |
| `uv sync --all-groups` | Everything, which the full test suite and `mypy` need |
| `uv run pytest -v` | Full suite |
| `uv run pytest -m "not slow"` | Fast feedback loop |
| `uv run ruff check --fix && uv run ruff format` | Lint and format |
| `uv run mypy src scripts tests` | Type check, strict |
| `uv run lint-imports` | The architecture rules |
| `uv run foreman run --scenario <name>` | Execute a scenario |
| `uv run foreman trace <run-id>` | Render a trace |
| `uv run foreman eval` | Golden suite |
| `uv run python -m foreman.mcp_server` | MCP server over stdio |
| `uv run foreman serve` | The API, the event streams and MCP over HTTP |
| `uv run uvicorn foreman.api.main:app --reload` | The same, with reload |

### Pre-commit

Runs `ruff`, `ruff format`, `mypy`, the import contracts, secret scanning, and a check that no file exceeds a size threshold. Fast enough not to be disabled, which is the only property of a pre-commit hook that matters.

---

## 2. Dependency management with uv

The complete dependency list with per-package rationale lives in [tech-stack.md](tech-stack.md); this section covers the workflow.

uv was chosen over pip, Poetry and pip-tools for four reasons that matter to this project:

- a real lockfile
- fast enough that CI is not left waiting on dependency resolution
- dependency groups, which keep the default install tiny
- one tool for the environment, installing, and running commands

### Layout

```toml
[project]
name = "foreman"
requires-python = ">=3.12"
dependencies = ["pydantic>=2.9", "pydantic-settings>=2.5", "httpx>=0.27", "typer>=0.12"]

[dependency-groups]
dev = ["pytest", "pytest-asyncio", "pytest-cov", "hypothesis", "ruff", "mypy", "import-linter", "pre-commit"]
# api · mcp · graph · models · rag · pgvector · obs — see tech-stack.md §4
```

The full file, including every group, the tool configuration and the `import-linter` contracts, is in [tech-stack.md §5](tech-stack.md#5-the-complete-pyprojecttoml). It is maintained in one place on purpose — a `pyproject.toml` duplicated across two documents drifts within a week.

**The base install is four packages.** Everything else is a group, which is what makes "runs on a clean clone with no services" true rather than just a hope. A reader who only wants to see the rules engine and the agent loop installs almost nothing.

### Lockfile discipline

| Rule | Why |
| --- | --- |
| `uv.lock` is committed | Reproducible builds |
| CI uses `uv sync --locked` | Fails if the lock is stale rather than silently resolving |
| Docker uses `--locked` | The image matches what was tested |
| Lock updates are their own commit | A dependency bump is never buried in a feature diff |

---

## 3. Configuration

Settings via Pydantic, loaded from the environment, with a feature flag for every optional service.

```python
class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="FOREMAN_", env_file=".env")

    env: Literal["dev", "test", "prod"] = "dev"

    # Provider chain per tier. A provider with no key is skipped.
    tier_small: list[str] = ["mock"]
    tier_large: list[str] = ["mock"]
    anthropic_api_key: SecretStr | None = None      # and one for each hosted provider

    runtime: Literal["native", "langgraph"] = "native"
    pattern: Literal["react", "plan_execute", "reflect", "route"] = "react"

    enable_graph_store: bool = False
    enable_pgvector: bool = False
    enable_langfuse: bool = False

    max_cost_per_run_cents: int = 10
    max_cost_per_day_cents: int = 100
    kill_switch: bool = False
```

A selection. The whole class is `src/foreman/core/config.py`, and `foreman config` prints what is in force, without the secrets.

Four properties:

- **Defaults are the zero-cost path.** `mock` provider, native runtime, no optional services. A clone with no `.env` works.
- **Secrets are `SecretStr`.** They do not appear in a repr, a log line or an error.
- **Every optional service has a flag**, and the code path when the flag is off is a tested fallback, not an exception.
- **Settings that cannot work together stop the start.** A service without its address, a webhook without its secret, or a hosted model with no local one to read documents is refused with a sentence that says so.

`.env.example` documents every variable. `.env` is git-ignored.

---

## 4. Optional services

```bash
docker compose up -d postgres    # pgvector
docker compose up -d neo4j       # graph backend
docker compose up -d ollama      # local models
docker compose up -d langfuse    # tracing UI, and the four services it needs
docker compose up -d foreman     # Foreman itself, and nothing else
docker compose up -d             # everything
```

| Service | Enables | Fallback when absent |
| --- | --- | --- |
| Neo4j | Cypher traversal at scale | In-memory graph |
| Postgres + pgvector | Persistent vector index | In-memory numpy |
| Ollama | Local model inference | Mock provider |
| Langfuse | Trace UI, datasets, scores | JSONL traces + CLI viewer |

Starting a service does not make Foreman use it. That is its switch in `.env`: `FOREMAN_ENABLE_PGVECTOR`, `FOREMAN_ENABLE_GRAPH_STORE`, `FOREMAN_ENABLE_LANGFUSE`, or `ollama` in a tier. Every port listens on this machine only, and every image is pinned to its content.

**Every fallback is tested in CI.** A fallback nobody tests is a fallback that does not work. You find that out at the worst possible moment: when the service it was meant to replace has just gone down.

---

## 5. Containers

Multi-stage build with uv, following the pattern uv documents for production images. Shortened here; the real one is the [Dockerfile](../Dockerfile).

```dockerfile
FROM python:3.12-slim@sha256:… AS builder
COPY --from=ghcr.io/astral-sh/uv:0.13.7@sha256:… /uv /bin/
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-install-project --all-groups --no-group dev
COPY README.md LICENSE ./
COPY src ./src
RUN uv sync --locked --no-editable --all-groups --no-group dev

FROM python:3.12-slim@sha256:…
RUN useradd --system --uid 1001 --home-dir /data foreman
COPY --from=builder /app/.venv /app/.venv
USER 1001
ENV FOREMAN_ENV=prod FOREMAN_RUN_STORE_URL=sqlite:////data/foreman.db
VOLUME /data
HEALTHCHECK CMD ["python", "-c", "…/health…"]
CMD ["foreman", "serve", "--host", "0.0.0.0"]
```

| Choice | Reason |
| --- | --- |
| Multi-stage | uv and build caches never reach the final image |
| Dependency layer before source | Source changes do not re-resolve dependencies |
| `--locked` | The image contains exactly what was tested |
| `--no-editable` | The project is installed into the venv, so only `.venv` is copied |
| Cache mounts | Fast rebuilds without fat layers |
| Non-root user | Baseline container hygiene |
| Healthcheck | Orchestrators need a liveness signal |
| Images pinned by digest | A tag can move, and then the image is not the one that was tested |
| `FOREMAN_ENV=prod` | Callers must authenticate. The container cannot tell this machine from another one |
| One volume, `/data` | Runs, traces, warehouse and audit log. The rest of the file system is read-only under compose |

Nobody can call a new container until it has a key:

```bash
docker compose exec foreman foreman keys create my-client --role buyer
```

The key is printed once. `scripts/smoke_test.sh` builds on the same steps to try an image from the outside. `scripts/stack_test.sh` starts every service in the compose file, switches them all on, and looks into Postgres, Neo4j and Langfuse for what Foreman wrote. Of Ollama it only asks for an answer, because a model is a download of its own. It uses its own project name and volumes, and the first time it downloads several GB.

---

## 6. CI/CD

### On every pull request

```mermaid
flowchart LR
    PR[pull request] --> L["lint — ruff check, ruff format"]
    PR --> T["types — mypy strict"]
    PR --> C["contracts — import-linter, the architecture invariants"]
    PR --> S["test — pytest in four parts, and search and the graph against a real Postgres and Neo4j"]
    PR --> I["base-install — four packages, no extras"]
    PR --> X["security — attack corpus, secret scan, dependency audit"]
    PR --> E["eval — golden suite, benchmarks, load with faults"]
    PR --> B["image — build and try, no push"]
    PR --> K["stack — every service in the compose file, started and used"]
```

All jobs run in parallel, and `all-green` passes only when every one of them has. That is the one check that the branch settings require on `main`. The evaluation gate is the distinctive one: **a pull request that regresses the golden traces, or raises cost per run by more than 20%, does not merge.** Thresholds and reporting: [evaluation.md](evaluation.md) §9.

### CI uses no paid API

Everything runs against the mock provider. A nightly workflow (`eval.yml`) runs three scenarios against a local model. Started by hand, it can use a hosted one, with a ceiling of one dollar and the keys behind an environment, when a routing or provider change needs evidence. A test suite that costs money per run is a test suite people learn to skip.

### On merge to main

The same checks again, and nothing is published ([ADR-029](decisions.md#adr-029--nothing-is-published-by-a-merge)).

### On tag

`release.yml` runs the checks once more, takes the notes from the changelog, builds and pushes the image with its version, signs where it came from, and creates the GitHub release. A release or a draft that is already there keeps its notes, and a draft is published. It stops when the tag, the version in `pyproject.toml` and a dated changelog section do not agree, and it waits for the reviewer of the `release` environment before it publishes.

**To rehearse it,** start the workflow by hand on the branch that holds the dated changelog. It runs the same checks, writes the same notes and builds the same image, in a job that is only allowed to read. It does not try the login to the registry, the push, the signature or the GitHub release: those happen for the first time with the first tag.

Process in [VERSIONING.md](../VERSIONING.md).

### Caching

`astral-sh/setup-uv` with its cache enabled, keyed on `uv.lock`, and Docker's layers in the Actions cache. The aim is a gate under five minutes, and it takes about three. A gate that short is one people wait for instead of merging around.

---

## 7. Environments

| | **dev** | **test** | **prod profile** |
| --- | --- | --- | --- |
| Provider | mock or local | mock | hosted with router |
| Runtime | native | both | native, or `langgraph` |
| Writes | Mock connectors | Mock connectors | Mock connectors — this project never writes to a real system |
| Store | SQLite | In-memory and temporary files | SQLite on a volume, pgvector for documents |
| Traces | JSONL | JSONL | Langfuse + JSONL |
| Budget | $0.10 a run, $1 a day | $0 | Configured, enforced |
| Auth | Off, and then only this machine is answered | Fixture principals | Required |

The "prod profile" is a configuration used to exercise the production code paths. **There is no production deployment**, and the repository does not pretend otherwise.

---

## 8. Release

Per [VERSIONING.md](../VERSIONING.md). The pre-tag checklist:

1. CI green on `main`.
2. Golden suite at 100%, evaluation report attached.
3. `CHANGELOG.md` updated with categorised entries.
4. README status table matches reality — this is the one that slips.
5. Version bumped in `pyproject.toml`, `uv lock` refreshed.
6. Docs describing changed modules updated in the same commit.
7. The date on the changelog section, in a release pull request, and a rehearsal on its branch.
8. Merge it, then push the tag. Approving the `release` environment publishes.

Release cuts by capability: [FOREMAN_SPEC.md](FOREMAN_SPEC.md) §11.

---

## 9. Sustaining engineering

What it takes to keep an agent system working after it ships, which is different from what it takes to build one.

### Routine

| Cadence | Task |
| --- | --- |
| Hourly | `foreman reviews age`: late items go to a manager, and the ones nobody took expire |
| Daily | `foreman reviews --stats`; `foreman canary`; `foreman metrics --compare baseline` |
| Weekly | `foreman drift`; `foreman cost --since 7d --group-by model` |
| Weekly | `foreman audit next`: the sampled check for silent errors. `foreman audit verify`: the log itself |
| Monthly | `foreman expire --older-than 90d --yes`, or whatever age was agreed; dependency updates |
| Quarterly | `foreman rules`: the ones that never fire, and thresholds against outcomes |
| On provider change | Re-benchmark cost and quality before switching |

**Nothing here starts by itself.** Foreman has no scheduler. Without a cron job for the first three rows, reviews do not age and nothing is ever deleted.

### The failure mode of neglect

An agent system does not fail loudly when neglected. It degrades: suppliers change document formats, extraction accuracy drifts down, more cases escalate, the review queue lengthens, reviewers start approving without reading, and silent errors rise. Every step is gradual and none of them page anybody.

The drift monitors and the sampled audit exist specifically to catch this, and they are the first things dropped when nobody owns the system. **Ownership is the actual control**; the monitoring is just how the owner finds out.

### Handover artefacts

| Artefact | For |
| --- | --- |
| [runbook.md](runbook.md) | Whoever is on call |
| [agent-architecture.md](agent-architecture.md) | Whoever changes behaviour |
| [observability.md](observability.md) | Whoever monitors it |
| Golden suite | Whoever needs confidence a change is safe |
| [decisions.md](decisions.md) | Whoever asks "why is it like this" |

### Feedback into the product

Real deployments produce information nothing else does. The loop:

1. Deployment surfaces a failure or a gap.
2. It becomes a scenario in the golden suite.
3. It becomes a fix, a rule change or a documented limitation.
4. The next deployment starts from a system that cannot regress on it.

A scenario that came from a real failure is worth ten invented ones, and the golden suite growing over time is the clearest available evidence that the system is actually being used.
