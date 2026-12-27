# Phase 1 — Deterministic core and the agent loop

> Status: built. No network, no key, no model: the answers of the model are scripted.

## What it delivered

- Business rules in tables that a buyer can read: [`rules/tables/`](../../src/foreman/rules/tables/)
- An agent loop with four ways to stop
- Tools, where reading and writing are different things
- Writes that cannot happen twice

## See it work

### 1. An ordinary order

```bash
uv run foreman run --scenario happy-path
```

`COMPLETED`, three lines `CONFIRMED`, in 4 steps. The target is 6 or fewer.

### 2. A price that is too high

```bash
uv run foreman run --scenario price-variance
```

Line `L1` is `ESCALATED`, and the rule that did it is named: `PRICE_TOL_003 v3`, with the numbers it saw. Line `L2` is confirmed all the same.

### 3. The same document twice

```bash
uv run foreman run --scenario duplicate-delivery
```

The document arrives two times, and the ERP is written once.

### 4. What happened, step by step

```bash
uv run foreman trace <the run ID that was printed>
```

Each step, each tool, and each rule with the reason.

## The tests behind it

```bash
uv run pytest tests/test_rules.py tests/test_native_runtime.py tests/test_tool_registry.py tests/test_resilience.py
```
