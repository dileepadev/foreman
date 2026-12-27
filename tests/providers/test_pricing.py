"""Prices, limits, and what the settings turn into."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from foreman.bootstrap import build, from_settings
from foreman.core.config import KEYLESS_PROVIDERS, KNOWN_PROVIDERS, Settings
from foreman.core.errors import BudgetExceeded
from foreman.governance.audit import AuditLog
from foreman.providers.base import CallOptions, ModelTier, StepKind, Usage, estimate_tokens
from foreman.providers.cost import Price, Spending, UnknownModel, price_table
from foreman.providers.registry import chosen, provider
from foreman.providers.router import Router
from foreman.utils.clock import FakeClock

HOSTED = sorted(KNOWN_PROVIDERS - KEYLESS_PROVIDERS)


def settings(**changes: object) -> Settings:
    return Settings(_env_file=None, **changes)  # type: ignore[arg-type,call-arg]


def test_a_model_without_a_price_cannot_be_used() -> None:
    picked = {"anthropic": {"small": "claude-haiku-5-5", "large": "brand-new"}}
    with pytest.raises(UnknownModel, match="brand-new"):
        chosen(settings(models=picked), "anthropic", ModelTier.LARGE)


@pytest.mark.parametrize("name", HOSTED)
@pytest.mark.parametrize("tier", [ModelTier.SMALL, ModelTier.LARGE])
def test_every_default_model_has_a_price(name: str, tier: ModelTier) -> None:
    model = chosen(settings(), name, tier)
    assert model.price.input > 0
    assert model.price.output > 0
    assert not model.price.free


def test_the_table_has_no_vendor_the_settings_do_not_know() -> None:
    table = price_table()
    assert set(table.models) == set(HOSTED)
    assert set(table.defaults) == {*HOSTED, "ollama"}


@pytest.mark.parametrize("name", HOSTED)
def test_the_dearest_first_call_fits_the_default_budget(name: str) -> None:
    """A default that its own budget refuses would never be used, and nobody would know."""
    price = chosen(settings(), name, ModelTier.LARGE).price
    assert price.at_most(8_000, 1024) <= settings().max_cost_per_run_cents


def test_a_long_prompt_moves_the_whole_call_to_another_price() -> None:
    haiku = price_table().price("anthropic", "claude-haiku-5-5")
    assert haiku.cost(Usage(input_tokens=100_000)) == Decimal(1)
    assert haiku.cost(Usage(input_tokens=100_001)) > Decimal(5)


def test_reading_and_writing_a_cache_have_their_own_prices() -> None:
    price = Price(
        input=Decimal(4),
        output=Decimal(20),
        cached=Decimal("0.2"),
        cache_write=Decimal(5),
        context=1000,
    )
    usage = Usage(input_tokens=1000, cached_tokens=600, cache_write_tokens=300, output_tokens=10)
    dollars = 100 * 4 + 600 * Decimal("0.2") + 300 * 5 + 10 * 20
    assert price.cost(usage) == dollars / Decimal(10_000)
    # Before the call nobody knows what the cache will hold, so none of it is assumed.
    assert price.at_most(1000, 10) == Decimal(1000 * 5 + 10 * 20) / 10_000


def test_text_in_any_script_is_guessed_high() -> None:
    assert estimate_tokens("a" * 300) >= 100
    # One character, one token, in many scripts.
    assert estimate_tokens("数" * 300) >= 300


async def test_a_refusal_to_spend_is_audited_once() -> None:
    clock, audit = FakeClock(), AuditLog()
    spending = Spending(per_run_cents=1, clock=clock, audit=audit)
    options = CallOptions(step=StepKind.DECIDE, run_id="r1", tenant_id="acme")
    for _ in range(3):
        with pytest.raises(BudgetExceeded):
            await spending.hold(options, Decimal(2))
    (entry,) = list(audit)
    assert (entry.action, entry.decision, entry.tenant_id) == ("budget:run", "denied", "acme")


def test_a_provider_with_no_key_is_left_out() -> None:
    assert provider(settings(), "anthropic", ModelTier.LARGE) is None


@pytest.mark.parametrize("name", HOSTED)
def test_a_provider_with_a_key_is_built(name: str) -> None:
    package = {"anthropic": "anthropic", "google": "google.genai"}.get(name, "openai")
    pytest.importorskip(package)
    built = provider(settings(**{f"{name}_api_key": SecretStr("k")}), name, ModelTier.LARGE)
    assert built is not None
    assert (built.name, built.local) == (name, False)


def _on_disk(folder: Path, **changes: object) -> Settings:
    return settings(
        run_store_url=f"sqlite:///{folder / 'f.db'}",
        trace_dir=str(folder / "traces"),
        warehouse_dir=str(folder / "warehouse"),
        audit_log=str(folder / "audit.jsonl"),
        **changes,
    )


def test_the_settings_become_a_chain(tmp_path: Path) -> None:
    pytest.importorskip("anthropic")
    pytest.importorskip("ollama")
    app = from_settings(
        _on_disk(
            tmp_path,
            tier_small=["ollama", "groq"],
            tier_large=["anthropic", "openai"],
            anthropic_api_key=SecretStr("k"),
        )
    )
    model = app.deps.model
    assert isinstance(model, Router)
    # Groq and OpenAI have no key, so they are not there to be tried.
    assert [(m.name, m.model_id) for m in model.each()] == [
        ("ollama", "qwen3:4b-instruct"),
        ("anthropic", "claude-opus-5-6"),
    ]


def test_without_settings_nothing_is_routed() -> None:
    assert not isinstance(build().deps.model, Router)


@pytest.mark.parametrize(
    ("changes", "missing"),
    [
        ({"enable_pgvector": True}, "pgvector_url"),
        ({"enable_graph_store": True}, "neo4j_password"),
        ({"enable_langfuse": True}, "langfuse_public_key"),
        ({"models": {"anthropic": {"small": "claude-haiku-5-5"}}}, "both a small and a large"),
        ({"models": {"acme": {"small": "a", "large": "b"}}}, "unknown provider"),
    ],
)
def test_a_service_that_cannot_work_is_refused_at_the_start(
    changes: dict[str, object], missing: str
) -> None:
    with pytest.raises(ValidationError, match=missing):
        settings(**changes)


def test_the_optional_services_are_used_when_switched_on(tmp_path: Path) -> None:
    pytest.importorskip("psycopg")
    pytest.importorskip("neo4j")
    pytest.importorskip("ollama")
    from foreman.rag.graph.store import Neo4jGraph
    from foreman.rag.pgvector_store import PgVectorIndex

    app = from_settings(
        _on_disk(
            tmp_path,
            enable_pgvector=True,
            pgvector_url=SecretStr("postgresql://nobody@127.0.0.1:1/none"),
            enable_graph_store=True,
            neo4j_password=SecretStr("k"),
            embedding_model="some-embedder",
        )
    )
    assert isinstance(app.library.retriever._index, PgVectorIndex)
    assert isinstance(app.graph._store, Neo4jGraph)
    assert app.library.retriever._embedder.model_id == "some-embedder"
