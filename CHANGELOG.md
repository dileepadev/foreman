# Changelog

All notable changes to this project are documented in this file.

Changes are organized into the following categories:

- **Added:** New features or functionality introduced to the project.
- **Changed:** Modifications to existing functionality that do not add new features.
- **Fixed:** Bug fixes that resolve issues or correct unintended behavior.
- **Removed:** Features or components that have been removed from the project.

## [Unreleased]

- Changes for the next release are available in development branches.

## [v0.1.2] - 2027-01-02

Updates Pillow for security. Foreman itself works as in v0.1.1.

### Fixed - v0.1.2

- Security update in the lock file and the container image: Pillow 13.1.0.
- The vulnerability check in CI has no exceptions any more. The one it had was for Pillow.

## [v0.1.1] - 2027-01-01

Repairs the release workflow. Foreman itself works as in v0.1.0.

### Fixed - v0.1.1

- The release workflow failed at its last step when the GitHub release already existed, after the image was published. It now keeps the notes that are there, and publishes the release if it is a draft.
- The checklist links in the pull request template open from a pull request.

## [v0.1.0] - 2026-12-31

The first release: an agent that handles the exceptions between a purchase order and what the supplier confirmed. Rules in code decide, a model reads and writes, and a person gets what neither may settle.

### Added - v0.1.0

- Initial project scaffolding and community standards documentation.
- Complete technical specification for Foreman, covering scope, capability coverage map, architecture, non-functional requirements, build plan and acceptance criteria.
- Design documentation set: architecture, process decomposition, agent architecture, memory, MCP, integration, retrieval, models, tech stack, security, observability, evaluation, scalability, operations and runbook.
- Thirty-one architecture decision records, including the alternatives rejected and what was deliberately left out.
- Glossary and documentation index.
- Phase-by-phase build plan with an explicit gate for each phase.
- Python package scaffold: `uv` project on Python 3.12 with a `src/foreman/` layout, a committed lockfile, and eight dependency groups so the base install stays at four packages.
- `core/errors.py` — the error taxonomy the rest of the system classifies against: `TransientError`, `PermanentError`, `ToolError`, `PolicyViolation` and `BudgetExceeded`.
- `core/config.py` — settings loaded from the environment, every credential a `SecretStr`, and a feature flag for each optional service. Defaults are the zero-cost path: both provider tiers resolve to the mock, so a clean clone runs with no credentials and no network.
- `foreman` command line entry point with `version` and `config`. `config` reports which providers hold credentials by name only, never their values.
- Quality gates wired up: `ruff`, `mypy --strict`, and three `import-linter` contracts enforcing the architectural boundaries described in `docs/architecture.md`.
- Pre-commit hooks including `gitleaks` secret scanning, verified to block a staged credential.
- Test suite covering the settings and error modules, both at 100%.

**The agent and its rules**

- Business rules as versioned decision tables. Every decision names the rule that made it, and money is exact.
- An agent loop with four ways to stop, and four designs to choose from: ReAct, plan first, check the work, and route.
- Twelve scenarios, from an ordinary order to a document that tries to give orders. `foreman run`, `foreman trace` and `foreman runs` show what happened.
- Writes that cannot happen twice, also when the answer is lost or the process is killed.
- A review queue: each case shows what was ordered, what was confirmed, which rule fired and what the contract says. `foreman reviews` approves, rejects or changes it.
- Memory with a budget: what does not fit is shortened by rule, and numbers are never changed.
- A second runtime on LangGraph, with a supervisor and workers that each have only the permissions they need. One test suite runs against both.

**Systems and documents**

- Four connectors, for ERP, CRM, procurement portal and logistics, each with its own way to log in, and mock systems that fail on request.
- For each field, one system that is trusted. Disagreements are shown and never settled silently.
- An MCP server written by hand, over stdio and HTTP, checked with the official client.
- Document loading and search that finds exact part numbers, answers with citations, and never shows that a document exists to somebody who may not read it. The index can live in SQLite or PostgreSQL.
- A supply graph for questions that need more than one step, in memory or in Neo4j.

**Models**

- Ollama, OpenAI, Anthropic, Google, Groq and OpenRouter behind one interface, with a chain for each size of model and a price list that refuses unknown models.
- Documents from outside are read on this machine only.
- Spending limits for each run and each day, held back before a call is made. `foreman hosted disable` and `FOREMAN_KILL_SWITCH` stop it all.

**Service, security and privacy**

- An HTTP API with live events, API keys, OAuth 2.1 and service accounts, limits for each tenant, and signed webhooks.
- Permission checks at the moment of the action, spending ceilings, and a set of attack documents that runs as a test with a model that obeys them all.
- Personal data is masked before a trace is written. `foreman erase` removes a supplier from every store, and `foreman expire` removes what is old.
- An audit log that shows when somebody changed it.

**Measuring**

- Traces on disk, and in Langfuse when switched on. A small warehouse turns them into metrics, with silent errors next to automation, always.
- `foreman eval` checks every scenario by its properties and compares it with a recorded run. With `--live` a real model answers, and it also passes when it obeys where the script does not.
- `foreman bench reading` measures how well a model reads ten awkward documents with known answers, and whether a wrong figure could pass for a sure one.
- A judge for what cannot be asserted, advisory until a person has graded the same runs. Shadow mode, drift reports, canary prompts and sampled audits.
- Benchmarks for agent designs and cost, with a floor of 35% for what routing saves, and a load test that breaks things on purpose.

**Delivery**

- A container image that runs without root, a compose file with every optional service, and workflows for checks, evaluation and release. Only a version tag publishes anything. Started by hand, the release workflow is a rehearsal that may only read.
- A test on every pull request that starts the whole compose file and looks into PostgreSQL, Neo4j and Langfuse for what Foreman wrote.
- Tests for the licences of what is installed, and for the links and paths in the documentation.

### Changed - v0.1.0

- `langgraph` is opt-in, also for the served API. Runs survive a restart without it.
- The Phase 0 gate no longer requires that the test suite collect zero tests. It was written assuming Phase 0 would be pure scaffolding, but the settings and error modules carry real behaviour, and `AGENTS.md` requires new behaviour to have a test.

### Fixed - v0.1.0

- A misspelled provider name in a tier chain was silently skipped rather than reported. `provider_configured()` answered "not configured" for any unrecognised name, which is indistinguishable from a provider whose credential is simply absent. Unknown names are now rejected when settings load; a missing credential still skips, as documented.
- Too many requests to a connector no longer count as an outage. The breaker opened on them and sent lines to people because Foreman was impatient.
- A burst of refusals slows a connector down once, and not once for each refusal.
- The first prompt never told the model to search the contracts, and a real model did not. Code now works out which lookups a line still needs, and the prompt says to follow it.
- A model could name a contract passage that does not exist in the reason a reviewer reads. A small one copied it from the example in its prompt. It is now struck out.
- A local model had five minutes for a whole answer, and a laptop needs more than that to read an order of eight lines. The limit is now for each silence.
- A price that could not be read could be written to the ERP. A real model read `0.2?` as 0.20 and was fairly sure of it, and the check against the page found the figure there. A figure with a question mark or a lost character behind it no longer counts as found, so the line goes to a person.
- A write that was sent and never answered was reported as failed. It is now its own outcome, and the reviewer is told that it may already be written.
- The trace view showed searches as `None of None` and did not know hand-offs and routing.
- Settings that do not go together end the command with a sentence, and not with a stack trace.
- `foreman erase` left the reviews, labels and notices of a supplier's orders, because they name the run and not the supplier, and then said that nothing was left.
- The keys that stop a line being written twice were ignored after two days and never deleted. Now they are deleted.
- Search in PostgreSQL missed its target of 200 ms with 10,000 chunks. The words are now scored in the database. Taking a document out took seconds, and an index was missing.

<!-- e.g., -->
<!-- Unreleased -->
<!-- v2.0.0 -->
<!-- v0.1.2 -->
<!-- v0.1.1 -->
<!-- v0.1.0 -->
<!-- v0.0.1 -->

[Unreleased]: https://github.com/dileepadev/foreman/branches
[v0.1.2]: https://github.com/dileepadev/foreman/releases/tag/v0.1.2
[v0.1.1]: https://github.com/dileepadev/foreman/releases/tag/v0.1.1
[v0.1.0]: https://github.com/dileepadev/foreman/releases/tag/v0.1.0
