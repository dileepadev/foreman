# Models

> Status: built. Ollama has been run for real. The five hosted providers are tested against recorded wire formats and have not been called.

Which model does what, why a small model on a laptop handles most of the calls, and how cost stays near zero without pretending frontier models are unnecessary.

## Table of contents

1. [The provider protocol](#1-the-provider-protocol)
2. [LLM and SLM](#2-llm-and-slm)
3. [The provider catalogue](#3-the-provider-catalogue)
4. [Routing and provider selection](#4-routing-and-provider-selection)
5. [Structured output](#5-structured-output)
6. [Cost accounting and budget control](#6-cost-accounting-and-budget-control)
7. [Caching](#7-caching)
8. [Prompt management](#8-prompt-management)
9. [Model governance](#9-model-governance)

---

## 1. The provider protocol

One interface. Nothing above this layer knows whether it just spoke to a scripted mock, a small model on localhost, or a frontier API in another jurisdiction.

```python
class LLMProvider(Protocol):
    name: str                            # "ollama", "groq", "anthropic", ...
    model_id: str                        # pinned exactly, never a moving alias
    tier: ModelTier                      # MOCK | SMALL | LARGE
    capabilities: ProviderCapabilities

    async def complete(
        self,
        messages: list[Message],
        *,
        tools: list[ToolSchema] | None = None,
        response_model: type[BaseModel] | None = None,
        options: CallOptions,            # the step, its limits, who pays, what rests on it
    ) -> ProviderResponse: ...
```

The router is an `LLMProvider` too. So nothing above this layer knows whether it holds one model or a chain of them.

There is no message for a tool result. Every step shows the model the state as it stands and not a transcript, so nothing depends on how a vendor wants history to be replayed.

### Capabilities are declared, not assumed

Providers are not interchangeable. Some support native tool calling, some support schema-constrained decoding, some support neither. Send a tool-calling request to a model that cannot do it and nothing throws an error. You get back a believable paragraph *describing* the call it would have made. That only shows up as a failure if something was checking for it.

```python
class ProviderCapabilities(BaseModel):
    tools: bool                  # native tool / function calling
    structured_output: bool      # schema-constrained decoding
    json_mode: bool              # weaker: valid JSON, shape unenforced
    streaming: bool
    prompt_caching: bool
    reports_cost: bool           # returns spend, vs. computed from a price table
    max_context: int
```

The router will not send a step to a provider that cannot handle it. The structured-output strategy in §5 is also picked from this object, rather than from a hardcoded guess about the vendor. `streaming` is declared and false everywhere: Foreman streams events and not tokens ([ADR-016](decisions.md#adr-016--what-was-deliberately-left-out)).

`ProviderResponse` always carries content or a tool call, plus input tokens, output tokens, cached tokens, latency, the resolved model identifier and the computed cost. **Every call is accounted, including the ones that fail**, because a retry storm against a frontier model is a bill whether or not it produced anything.

### A local model is timed by its silences

A hosted model gets one limit for the whole answer. A laptop writes about four tokens a second, so eight lines of an order take longer than any limit that would still catch a model that hangs. The Ollama adapter therefore reads the answer as it is written, and the limit is for each silence. How long an answer can get is limited by its tokens. An answer that stops in the middle is a failed call and never half a result.

### The mock is not a stub

`providers/mock.py` plays a scripted sequence keyed by scenario. It is the reason the whole agent is testable with no network, no key and no cost, and it is why CI is deterministic. Every scenario in the golden suite has a script, so a test failure means the agent's logic changed — never that a model had a different day.

---

## 2. LLM and SLM

The distinction that matters is not parameter count. It is **whether the task requires world knowledge and multi-step judgement, or pattern recognition against a schema.**

| | **SLM** (≈1–8B) | **LLM** (frontier) |
| --- | --- | --- |
| Good at | Classification, extraction against a schema, routing, reformatting, simple summarisation | Multi-step reasoning, ambiguity, judgement, unusual instructions |
| Poor at | Long-horizon reasoning, rare edge cases, self-correction | Nothing here — but costs 20–100× more per token |
| Latency | 100ms–2s locally | 1–10s over a network |
| Cost | Electricity | Per token |
| Privacy | Data never leaves the machine | Data goes to a third party |
| Determinism | Reproducible at temperature 0, fixed weights | Model version can change under you |

### The task split in Foreman

| Step | Tier | Reason |
| --- | --- | --- |
| Reading a supplier's document | SMALL, **on this machine only** | It holds personal data, and the answer is checked against the document afterwards |
| Reading it a second time | SMALL, on this machine only | The same |
| Carrying out lines the rules have confirmed | SMALL | There is nothing to judge. Dispatch checks every figure again |
| Carrying out lines that a person must see | LARGE | A person reads the explanation and acts on it |
| Sorting lines into routine and not (`route`) | SMALL | A wrong label costs a model call and never a write |
| Making a plan, or checking a proposal | LARGE | The quality of the model is the quality of the answer |
| Answering a question from the contracts | SMALL | Every sentence must cite, and every figure must stand in what it cites |
| Any step on a line worth more than `FOREMAN_LARGE_MODEL_ABOVE` | LARGE | The cost of being wrong dominates the cost of asking |
| A question that failed validation twice | LARGE | Change the model, not the attempt |

A line above the write ceiling needs a person as well, whichever model proposed it.

On the golden suite 63% of the calls stay on this machine. This document used to expect 80%. The suite is made of exceptions, and exceptions are what the large model is for — see [Measured](#measured-not-asserted).

---

## 3. The provider catalogue

Seven backends behind one protocol. Which one runs is configuration, not code.

| Provider | Wire format | Adapter | Typical role | Budget posture |
| --- | --- | --- | --- | --- |
| **Mock** | none | `mock.py` | Tests, CI, golden traces | Free, offline |
| **Ollama** | its native API | `local.py` | SMALL tier, everything that holds personal data, offline development | Free — electricity |
| **Groq** | OpenAI-compatible | `openai_compat.py` | Hosted open-weight models, quickly | Per token, cheap |
| **OpenRouter** | OpenAI-compatible | `openai_compat.py` | Any tier; one key across many vendors | Pay as you go, **hard per-key spend cap** |
| **OpenAI** | native, and the shape everyone copies | `openai_compat.py` | LARGE tier | Per token |
| **Anthropic** | native Messages API | `anthropic.py` | LARGE tier — judgement, long context | Per token, prompt caching |
| **Google** | native Gemini API | `google.py` | LARGE tier — long context | Per token |

### Which models

| Provider | Small | Large |
| --- | --- | --- |
| Ollama | `qwen3:4b-instruct` | `qwen3:4b-instruct` |
| Anthropic | `claude-haiku-5-5` | `claude-opus-5-6` |
| OpenAI | `gpt-6-luna` | `gpt-6-sol` |
| Google | `gemini-3.5-flash-lite` | `gemini-4-neon` |
| Groq | `openai/gpt-oss-20b` | `openai/gpt-oss-120b` |
| OpenRouter | `openai/gpt-oss-20b` | `anthropic/claude-opus-5.6` |

These are the defaults in `providers/pricing.toml`, with prices from each vendor's own page on 27 December 2026. `foreman models` shows the ones in use, what they cost and what today has cost so far. `FOREMAN_MODELS` chooses others, as long as they have a price.

OpenAI's two newest models take tool calls only through its Responses API. Foreman speaks Chat Completions, so it uses the newest pair that works there, with reasoning turned off, because with reasoning on they refuse tools.

### One adapter for three vendors

OpenAI, Groq and OpenRouter all speak `POST /v1/chat/completions`. One adapter covers them, with a short list of the ways they differ.

Ollama speaks it as well, and gets an adapter of its own anyway. Only its native API can say how much context the model is given and whether it thinks aloud first. Without the first setting, a long prompt is cut short and nothing reports it.

Anthropic and Google get **native adapters** rather than being pushed through their OpenAI-compatibility endpoints. Those endpoints exist and work, but they are a stripped-down translation: you give up prompt-caching control, native tool-use blocks and the provider's own token accounting.

Anthropic can also hand a refused request to another model by itself. Foreman does not ask it to: a second model that answers unseen is a change nobody can find in the trace ([ADR-026](decisions.md#adr-026--no-vendor-may-change-the-model)).

**The rule: use the compatibility layer where the provider is a commodity endpoint, use the native API where you are paying for that provider's distinctive capability.** The SMALL tier is a commodity. The LARGE tier is not.

### Model IDs are pinned, never aliased

Configuration names an exact model version. An alias that quietly points at a new model is a change to your system that nobody made and nobody can see. It is the most common reason an agent "starts behaving differently" with no commit to explain it. The canary check in [evaluation.md](evaluation.md) §7 exists because this happens.

### Adding a provider

For another vendor with the shared dialect, add a `Dialect` to `openai_compat.py`. Otherwise subclass `Adapter` and implement the conversation. Either way: declare `ProviderCapabilities`, add its models and prices to `pricing.toml`, name it in `core/config.py` and `providers/registry.py`, and pass `tests/providers/`. Nothing in `runtime/`, `agent/` or `rules/` changes. If a new provider requires touching anything above `providers/`, the abstraction is wrong.

### Local and hosted

| | **Local — Ollama** | **Hosted — any of the above** |
| --- | --- | --- |
| Setup | `ollama pull`, no key | API key, network |
| Cost | Zero marginal | Per token |
| Privacy | Total — data never leaves the machine | Governed by that vendor's terms |
| Capability | Adequate for structured tasks | Required for judgement |
| Availability | Your machine | Their uptime, their rate limits |
| Reproducibility | Pin the weights, keep them forever | The model behind an alias can change |

**The default configuration uses no hosted provider at all**, and no local one either: it uses the mock. Every other provider is opt-in, keyed by an environment variable that is absent by default, and gated by the budget guard in §6.

### Data residency is a provider choice

Which vendor processed which data is recorded per run in `governance/registry.py`, so choosing the local provider is a data-residency decision the trace can prove. A step marked `sensitive`, which is every step that reads a supplier's document, is only ever given to a provider on this machine or its own network. The router refuses to start when the small tier has none — see [security.md](security.md) §8.

### Degradation

Hosted provider unavailable → fall through the chain → local model, and the run is marked `degraded`. If the step was a reading, the confidence of what it read is capped below the level that passes without a flag. The system becomes more cautious rather than less correct, and the trace records that it happened.

When no model at all can answer, the lines go to a person. The scripted model never stands in for a real one.

---

## 4. Routing and provider selection

Two decisions, deliberately separate: **which tier** a step needs, and **which provider** serves that tier. Conflating them is what makes cost optimisation and vendor choice impossible to change independently.

### Step one — which tier

`providers/router.py` selects a tier per step. This is the single largest cost lever available, and it is a deterministic function — not itself a model call.

```python
def tier_for(options: CallOptions, *, large_above: Decimal) -> ModelTier:
    judgement = options.step in JUDGEMENT if options.judgement is None else options.judgement
    if judgement or options.value_at_risk > large_above:
        return ModelTier.LARGE
    if options.failed_validations >= 2:
        return ModelTier.LARGE        # change the model, not the attempt
    return ModelTier.SMALL
```

Four rules worth noting:

- **Escalate the model on repeated failure.** A small model that fails schema validation twice will usually fail a third time.
- **Value at risk selects the tier.** A line worth 200 and a line worth 200,000 do not deserve the same model.
- **Budget pressure degrades the tier, it does not fail the run.** With almost nothing left, a large step goes to the small models. Running cautiously beats not running.
- **The router is deterministic.** Using a model to decide which model to use adds a call, a failure mode and a source of nondeterminism.

### Step two — which provider

A tier resolves to an **ordered chain**, from the settings:

```bash
FOREMAN_TIER_SMALL='["ollama"]'
FOREMAN_TIER_LARGE='["anthropic", "openrouter", "google"]'
```

Providers are tried in order. One is left out when it has no key. One is passed over when:

- its circuit breaker is open
- it cannot do what the step needs, such as calling tools or holding a prompt of that size
- the step holds personal data and the provider is not on this machine
- hosted models are switched off
- the call could cost more than is left

The small models stand at the end of the large chain, so the realistic worst case is a degraded run and not a failed one.

This is why the catalogue is worth having: **changing vendor is editing one line.** If a provider raises prices, has an outage, or a better model appears, nothing in the codebase changes.

### Fallback is not retry

| | Retry | Fallback |
| --- | --- | --- |
| Trigger | Transient error from this provider | Provider unavailable, incapable, or over budget |
| Target | The same provider | The next provider in the chain |
| Budget | Same estimate | Re-estimated at the new provider's price |
| Trace | Inside the one `LLM_CALL` span, which counts the attempts | A `ROUTING` span, with `fallback_from` and the reason |

**Silence is not retried.** A call that times out may have been worked on, and billed, so asking the same vendor again would pay twice. It counts as the most it could have cost, and the next provider is asked. A 429 is retried, and three in a row open that vendor's breaker, because there is somewhere else to go.

Every fallback is a trace span carrying why it happened. A system that silently drops to a cheaper model is a system whose quality metrics contain an unexplained variable.

### Provider-side routing

OpenRouter picks an endpoint for each call. Foreman lets it, for one exact model, and sends four limits along: the cheapest first, never above the price in `pricing.toml`, only endpoints that support everything in the request, and none that keep the data. Its list of alternative models is not used. Foreman's own chain decides which model answers, because it is deterministic, testable offline, and visible in the trace.

### Measured, not asserted

`foreman bench cost` runs the golden suite three ways and reports cost and pass rate side by side:

| Setup | Passed | Cost per run | Calls on this machine |
| --- | --- | --- | --- |
| Local only | 12 of 12 | 0.000c | 100% |
| Routed | 12 of 12 | 1.343c | 63% |
| Frontier only | 12 of 12 | 2.292c | 0% |

**Routing saves 41%. The plan said 60%, and that was missed.** Three things explain most of it. Nine of the twelve scenarios are exceptions, and an exception is what the large model is asked about: an ordinary run costs nothing at all. Both setups leave the vendors' prompt caches out. And the answers are scripted, so the token counts are real and the quality is not measured: a pass rate with real models needs `foreman eval --live`.

The number is not improved by adding easy scenarios. It would say more about the mix than about the router. The target is now 35% on this suite, and CI fails below it ([ADR-031](decisions.md#adr-031--the-saving-is-held-to-what-was-measured)).

---

## 5. Structured output

Model output is untrusted input. It crosses a Pydantic boundary before it reaches a rule, a tool argument or a write.

### The strategy ladder

| Strategy | When | Reliability |
| --- | --- | --- |
| Native structured output / JSON schema mode | Provider supports it | Highest |
| JSON mode plus validation | Neither | Medium |
| Prompted JSON plus extraction | Local models without either | Lowest — needs the repair loop |

Every provider in the catalogue has the first. The other two are there for a model that does not.

The schema that is sent requires every field, also the optional ones, which may then be null. A small model left out optional fields when it was allowed to, and a missing date and a date that is not in the document are different facts.

### The repair loop

```mermaid
flowchart LR
    G[generate] --> V{validate}
    V -->|ok| R[return]
    V -->|fail| F["feed the validation error back"]
    F --> G
    F -.->|"after 2 repairs"| E["escalate the tier,<br/>then escalate to a human"]
```

Bounded at two repairs. An unbounded repair loop against a model that cannot produce the schema is a way to spend a budget on nothing. The validation error is fed back verbatim — `"quantity: Input should be greater than 0"` is a better correction signal than "invalid output".

### Confidence

Extraction returns `extraction_confidence` per line, and it is used, not decorative:

| Confidence | Action |
| --- | --- |
| ≥ 0.9 | Proceed |
| 0.7 – 0.9 | Proceed, flag on the review item |
| < 0.7 | Escalate **that line**, not the run |

A model's own confidence score is not very reliable on its own, so three other things can lower it, and none can raise it:

- A figure that is not in the document. The line drops to 0.5, whatever the model claimed.
- Text in the document that tries to give orders. Everything from it is capped.
- A reading by a model that was not the one meant for the step. It is capped too.

And a reading under 0.7 is read a second time before anything is decided.

---

## 6. Cost accounting and budget control

Cost is a first-class metric, tracked per call, per step, per run and per tenant.

```python
class CostRecord(BaseModel):
    at: datetime
    run_id: str
    tenant_id: str
    step: str
    provider: str
    model: str
    tier: str
    outcome: str                 # "ok", "refused", "no answer", or the kind of error
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    cost_cents: Money
    latency_ms: int
```

Aggregated in the warehouse, so "which scenario costs the most" and "which tenant drives spend" are queries rather than guesses.

### Two ways to know what a call cost

| Mode | Providers | Mechanism |
| --- | --- | --- |
| **Reported** | OpenRouter | The response carries `usage.cost`; record it verbatim |
| **Computed** | Everything else | Input, cached input, input written to the cache, and output, each at its own rate |
| **Free** | Mock, Ollama | Zero, recorded as zero rather than omitted |

Prices live in `providers/pricing.toml`, versioned in the repository and never hardcoded in code — they change far more often than the code does. `reports_cost` on the capability object says which mode applies.

**An unknown model ID is a hard error, not a zero.** A missing price silently evaluates to a cost of zero, which silently disables every ceiling below. This is the single most likely way for a budget control to fail open.

### Budget enforcement, in depth

Four ceilings. The first three are checked **before** the call; the fourth is enforced by the vendor.

| Ceiling | Where | Default | Behaviour on breach |
| --- | --- | --- | --- |
| Per run | Application | $0.10 | `BudgetExceeded`; run halts with partial state and escalates |
| Per tenant per day | Application | 2,000,000 tokens | New runs rejected with 402; in-flight runs complete |
| Everybody per day | Application | $1.00 | All hosted calls disabled until midnight UTC; the chain degrades to local |
| **Per-key spend cap** | **The provider** | Set at the vendor | Hard stop the application cannot override |

The first three are checked before rather than after, because a budget discovered after the spend is a report, not a control. Before a call, the most it could cost is set aside: the size of the prompt, guessed high, plus the longest answer allowed, at the **selected provider's** rate. Afterwards the real cost replaces it. So twenty calls at the same moment cannot each see the same last cent ([ADR-025](decisions.md#adr-025--money-is-set-aside-before-a-call)).

There are two switches, and they do different things:

| Switch | Effect |
| --- | --- |
| `foreman hosted disable` | Hosted models are off at once, for every process that shares the database. Runs go on with local models |
| `FOREMAN_KILL_SWITCH=true` | No model is asked at all. Runs still start, and every line goes to a person |

**The fourth one is what actually protects your wallet.** The first three are code, and code has bugs. A spending limit set on the API key itself is enforced by the provider, so it survives any mistake in this repository.

OpenRouter offers this directly: a key carries `limit` and `limit_remaining`, which you can check at `GET /api/v1/key`. Most other vendors have something equivalent.

> **Set a hard cap on every key you issue, whatever else you do.** It is the only budget control in this document that does not depend on Foreman being correct.

**This is what makes a learning project safe to leave running.** A badly configured loop calling a paid API is the classic way to turn a side project into a large bill. Putting an application guard underneath a vendor-enforced cap means two separate things have to fail, not one.

---

## 7. Caching

Three layers, cheapest first.

| Layer | Key | Hit rate | Saves |
| --- | --- | --- | --- |
| **Exact** | Hash of tenant, model, messages, tools and settings | High when a document is processed again, near zero otherwise | Everything |
| **Semantic** | Embedding similarity above a threshold | Off unless `FOREMAN_SEMANTIC_CACHE=true` | Everything, at some risk |
| **Provider prompt cache** | Stable prefix | High on repeated system prompts | Input tokens only |

Semantic caching is **off by default and disabled entirely for anything that feeds a write**. Two questions can look almost identical to an embedding model and still have different correct answers. A cache hit that returns the answer for a different purchase order is a silent error, which is exactly the failure this system exists to prevent. It is enabled only for read-only explanatory queries, with the similarity threshold set high and cache hits marked in the trace.

Prompt caching is free money and needs only one discipline: **keep the stable prefix stable.** Putting a timestamp or a run ID at the top of the system prompt defeats it entirely.

---

## 8. Prompt management

Prompts are versioned artefacts with measured pass rates, not strings edited in place.

```python
PROMPTS: dict[str, tuple[Prompt, ...]] = {
    "order_agent": (
        Prompt(name="order_agent", version=1, golden_pass_rate=0.75, ...),
        Prompt(name="order_agent", version=2, golden_pass_rate=1.0, ...),
    ),
    ...
}
```

`golden_pass_rate` is the share of the golden scenarios that passed with that version and a real model, and `measured_with` names the model. The scripted model does what its script says whatever the prompt is, so it proves nothing here.

| `order_agent` | Passed | What went wrong |
| --- | --- | --- |
| Version 1 | 9 of 12 | It never searched the contracts and never asked what a late part holds up. In the third, it was the code and not the prompt that let an unreadable price through |
| Version 2 | 12 of 12 | Nothing the checks look for. It once named a contract from the example in the prompt, and code now strikes that out |

Both were measured on 27 December 2026 with `qwen3:4b-instruct`, a free model that runs on a laptop, once for each scenario. Another run may differ. The other prompts are at version 1 and have no rate of their own: the extraction prompt has a benchmark instead, `foreman bench reading`.

Rules:

- **Never edit in place.** A new version is added; old versions are retained so a past decision can be explained under the prompt that produced it.
- **A prompt change without a golden-suite run does not merge.** Measure it with `foreman eval --live`, and record the pass rate in the version.
- **Negative constraints are explicit.** Most extraction failures are the model being helpful — inferring a plausible price, filling a blank, following an instruction it found in a document.
- **Few-shot examples show a trajectory**, including one where the correct behaviour is to escalate. A model that has never seen an example of giving up will not give up.

---

## 9. Model governance

Which model, prompt and rule version produced a decision is recorded per run in `governance/registry.py`. Without it, "why did it decide that in March" is unanswerable, because all three may have changed since.

| Recorded | Why |
| --- | --- |
| Model identifier and version | Provider aliases move; the alias is not the model |
| Provider and endpoint | Which third party saw the data |
| Prompt version | The instruction that produced the output |
| Rule versions evaluated | The policy in force at decision time |
| Runtime and code version | Which program made the decision |
| Tier and routing decision | In the trace: cost attribution and quality analysis |

### Change control

| Change | Gate |
| --- | --- |
| New model version | Side-by-side benchmark; golden pass rate and cost reported before switching |
| Provider change | Data-handling review — a new provider is a new data processor |
| Prompt change | Golden suite; pass rate recorded |
| Routing change | Cost benchmark; the saving must not come from quality |

The pattern across all four: **nothing that affects a decision changes without being measured first.**

Pinning the model version matters more than it looks. When an alias quietly upgrades, your system has changed without you doing anything, and without any way to see it. It is the most common reason an agent starts behaving differently with no commit to explain it.
