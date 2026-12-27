# Phase 2 — Protocol and integration

> Status: built. The four systems are mocks that speak real HTTP. More in [mcp.md](../mcp.md) and [integration.md](../integration.md).

## What it delivered

- An MCP server written by hand, and a client
- Connectors for ERP, CRM, procurement portal and logistics, each with its own way to log in
- One trusted system for each field, and conflicts that are shown
- Memory with a budget

## See it work

### 1. The same run, through MCP

```bash
uv run foreman run --scenario happy-path --mcp
```

The same result as in phase 1. The tools now live in a second process.

### 2. Speak the protocol by hand

```bash
printf '%s\n' \
  '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"by-hand","version":"0"}}}' \
  '{"jsonrpc":"2.0","method":"notifications/initialized"}' \
  '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' \
  | uv run python -m foreman.mcp_server
```

Two answers, one for each request that has an `id`. The second lists the tools with their schemas.

### 3. Two systems that disagree

```bash
uv run foreman run --scenario conflicting-source
```

`unit_price: erp says 22.00, portal says 23.50`, and a person is asked. Neither price is chosen silently.

### 4. A system that fails now and then

```bash
uv run foreman run --scenario connector-flapping
uv run foreman health
```

The run is completed, because the calls are tried again. `health` shows the state of each connection.

## The tests behind it

```bash
uv run pytest tests/test_mcp.py tests/test_connectors.py tests/test_memory.py
```

## What it does not do

MCP sampling and roots work and are tested, and no scenario uses them.
