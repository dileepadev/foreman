# Phase 3 — Knowledge

> Status: built. More in [retrieval.md](../retrieval.md).

## What it delivered

- Loading of contracts and price lists, which reads only what has changed
- Search by meaning and by exact words together, and only in what the caller may see
- Answers with citations, that show when two documents disagree
- A supply graph for questions with more than one step

## See it work

### 1. Ask the contracts

```bash
uv run foreman ask "What price increase is allowed for VLV-300-B?"
```

5%, with the clause it comes from. Below it: the older contract says 3%, and which of the two is newer.

### 2. Ask something they do not say

```bash
uv run foreman ask "Who won the football match?"
```

`The documents do not answer this.`

### 3. The graph

```bash
uv run foreman graph rebuild
```

How many links there are, and which parts, orders and sites depend on which supplier.

## The tests behind it

```bash
uv run pytest tests/test_retrieval.py tests/test_graph.py tests/test_ingestion.py
```

## What it does not do

There is no re-ranker. The default embedding is a hash of letter groups; `FOREMAN_EMBEDDING_MODEL` names a real one in Ollama. The tests against a real PostgreSQL and a real Neo4j need `FOREMAN_TEST_PGVECTOR_URL` and `FOREMAN_TEST_NEO4J_URL`. CI has both. Elsewhere those tests are skipped, and Neo4j is tested against a stand-in for its driver.
