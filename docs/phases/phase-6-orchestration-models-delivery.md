# Phase 6 — Orchestration, models and delivery

> Status: built. More in [agent-architecture.md](../agent-architecture.md), [models.md](../models.md) and [scalability.md](../scalability.md).

## What it delivered

- A second runtime on LangGraph, with a supervisor and workers
- Four agent designs that can be compared
- Six model providers, with a chain for each size of model, spending limits and a price list
- A container image, a compose file, workflows and a load test

## See it work

### 1. The same work on LangGraph

```bash
uv run foreman run --scenario price-variance --runtime langgraph --trace
```

The same decision as in phase 1. The trace shows which worker had the case, from `verification` to `escalation`.

### 2. Compare agent designs

```bash
uv run foreman bench patterns
```

All four get 12 of 12 right. Planning first uses the fewest tokens.

### 3. What does routing save?

```bash
uv run foreman bench cost
```

**41%.** The plan said 60%, and that was missed. The target is now 35%, and [ADR-031](../decisions.md#adr-031--the-saving-is-held-to-what-was-measured) says why.

### 4. Switch everything off

```bash
uv run foreman writes disable
uv run foreman run --scenario happy-path
uv run foreman writes enable
```

The run is finished, nothing is written, and each line waits for a person. `uv run foreman hosted disable` does the same for paid models.

### 5. Break it on purpose

```bash
uv run python scripts/load_test.py
```

About a minute. A slow model, a burst, an ERP that loses every answer, and an outage. Each part says whether its target was met.

### 6. In a container

```bash
docker compose up --build --detach foreman
curl -s localhost:8000/health
docker compose down
```

It answers, and runs without root. `down` keeps the data; with `--volumes` it goes too.

## The tests behind it

```bash
uv run pytest tests/conformance tests/providers tests/test_graph_runtime.py tests/test_patterns.py tests/test_workflows.py
```

## What it does not do

The hosted providers were tested against recorded forms of their answers and never with a real key. Ollama was used for real. The release workflow has not run, because nothing has been released.
