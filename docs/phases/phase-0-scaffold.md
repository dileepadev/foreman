# Phase 0 — Scaffold

> Status: built. The specification is in [FOREMAN_SPEC.md](../FOREMAN_SPEC.md#10-build-plan).

## What it delivered

- Settings that need no configuration, and refuse what does not make sense
- Error types that say whether trying again can help
- Checks for style, types, tests and architecture, from the first day

## See it work

### 1. Install and test

```bash
uv sync --all-groups
uv run pytest
```

Everything passes. Some search tests are skipped: they need a PostgreSQL server, and CI has one.

### 2. The settings

```bash
uv run foreman config
```

What is in effect. Of a key you see only that it is there.

### 3. The architecture is checked, not trusted

```bash
uv run lint-imports
```

`Contracts: 3 kept, 0 broken.` Import something from `foreman.rules` in a file under `agent/`, and it fails.

## The tests behind it

```bash
uv run pytest tests/test_config.py tests/test_errors.py tests/test_architecture.py
```
