# Phase 4 — Observability and evaluation

> Status: built. More in [observability.md](../observability.md) and [evaluation.md](../evaluation.md).

## What it delivered

- A trace of every run, on disk, without personal data
- A small warehouse, and metrics in which silent errors stand next to automation
- Twelve scenarios that are checked by their properties
- Shadow mode, drift reports, canary prompts, and a judge

## See it work

### 1. The golden suite

```bash
uv run foreman eval
```

12 times `pass`. Each run is also compared with a recorded one for steps and tokens.

### 2. What would it have done?

```bash
uv run foreman shadow
```

Past documents are decided again and nothing is written. The table to look at is the one with the word `BLOCKER`: it must say 0.

### 3. The numbers

```bash
uv run foreman run --scenario price-variance
uv run foreman metrics
uv run foreman rules
```

`silent_error_rate` is `not measured` until somebody has checked runs. It is never shown as 0 before that. `rules` also lists the rules that never fire.

### 4. Is it still the same model?

```bash
uv run foreman canary
```

Four fixed questions, with `pass` or `fail`.

### 5. How well does a real model do?

```bash
export FOREMAN_TIER_SMALL='["ollama"]' FOREMAN_TIER_LARGE='["ollama"]'
uv run foreman eval --live
uv run foreman bench reading
```

A model on your own machine costs nothing. On a laptop the first takes about 25 minutes and the second about 15.

## The tests behind it

```bash
uv run pytest tests/test_observability.py tests/test_evaluation.py
```

## What it does not do

**The judge does not decide anything yet.** Its agreement with a person has not been measured, because that needs about 100 runs that a person has graded: `foreman judge sheet`, then `foreman judge calibrate`.
