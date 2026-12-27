"""From the names in the settings to providers that can be called.

A name with no key is left out, which is normal. A model with no price is an error, which
is on purpose: see :class:`~foreman.providers.cost.UnknownModel`.
"""

from __future__ import annotations

from pydantic import SecretStr

from foreman.core.config import Settings
from foreman.governance.audit import AuditLog
from foreman.governance.controls import Controls
from foreman.obs.tracing import Tracer
from foreman.providers.base import EmbeddingProvider, LLMProvider, ModelTier
from foreman.providers.cache import ResponseCache
from foreman.providers.cost import FREE, Price, Spending, price_table
from foreman.providers.mock import MockProvider
from foreman.providers.router import RESERVE, Router
from foreman.providers.vendor import Model, Vendor
from foreman.utils.clock import Clock
from foreman.utils.sqlite import Database

__all__ = ["chosen", "provider", "routed"]


class _Scripted:
    """A script, priced and placed so that a chain can end with it."""

    price = FREE
    local = True

    def __init__(self, script: LLMProvider) -> None:
        self.name = script.name
        self.model_id = script.model_id
        self.tier = ModelTier.MOCK
        self.capabilities = script.capabilities
        self.complete = script.complete


def chosen(settings: Settings, name: str, tier: ModelTier) -> Model:
    """The exact model a provider uses for a tier, and its price."""
    small = tier is ModelTier.SMALL
    table = price_table()
    picked = settings.models.get(name) or table.defaults[name]
    model_id = picked["small" if small else "large"]
    price: Price = FREE if name == "ollama" else table.price(name, model_id)
    return Model(model_id=model_id, tier=tier, price=price)


def provider(
    settings: Settings,
    name: str,
    tier: ModelTier,
    *,
    script: LLMProvider | None = None,
    clock: Clock | None = None,
) -> Vendor | None:
    """One provider, or ``None`` when it has no key."""
    if not settings.provider_configured(name):
        return None
    if name == "mock":
        return _Scripted(script or MockProvider())
    model = chosen(settings, name, tier)
    if name == "ollama":
        from foreman.providers.local import OllamaProvider

        return OllamaProvider(model, settings.ollama_base_url, clock=clock)
    key: SecretStr = getattr(settings, f"{name}_api_key")
    if name == "anthropic":
        from foreman.providers.anthropic import AnthropicProvider

        return AnthropicProvider(model, key, clock=clock)
    if name == "google":
        from foreman.providers.google import GoogleProvider

        return GoogleProvider(model, key, clock=clock)
    from foreman.providers.openai_compat import OpenAICompatible

    return OpenAICompatible(name, model, key, clock=clock)


def routed(
    settings: Settings,
    db: Database,
    *,
    script: LLMProvider,
    tracer: Tracer | None = None,
    audit: AuditLog | None = None,
    controls: Controls | None = None,
    embedder: EmbeddingProvider | None = None,
    clock: Clock | None = None,
) -> tuple[Router, ResponseCache | None]:
    """The chains the settings describe. ``script`` is who ``mock`` stands for."""
    small, large = (
        [
            found
            for name in names
            if (found := provider(settings, name, tier, script=script, clock=clock))
        ]
        for tier, names in (
            (ModelTier.SMALL, settings.tier_small),
            (ModelTier.LARGE, settings.tier_large),
        )
    )
    cache = None
    if settings.cache_seconds:
        cache = ResponseCache(
            db,
            ttl_seconds=settings.cache_seconds,
            embedder=embedder if settings.semantic_cache else None,
            clock=clock,
        )
    spending = Spending(
        db,
        per_run_cents=settings.max_cost_per_run_cents,
        per_day_cents=settings.max_cost_per_day_cents,
        clock=clock,
        audit=audit,
    )
    router = Router(
        small,
        large,
        spending,
        tracer=tracer,
        controls=controls,
        cache=cache,
        clock=clock,
        large_above=settings.large_model_above,
        reserve_cents=RESERVE * settings.max_cost_per_run_cents,
        stopped=settings.kill_switch,
    )
    return router, cache
