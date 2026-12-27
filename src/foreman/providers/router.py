"""Which model a step needs, and who serves it.

Two decisions, kept apart so that cost and vendor can change without each other. Neither
is made by a model: that would add a call, a way to fail, and a reason for two identical
runs to differ.

See ``docs/models.md`` section 4.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Iterator, Sequence
from contextlib import suppress
from decimal import Decimal

from pydantic import BaseModel, ValidationError

from foreman.core.errors import BudgetExceeded, ForemanError, TransientError
from foreman.core.jsonsafe import dumps
from foreman.governance.controls import HOSTED, Controls
from foreman.obs.tracing import SpanKind, Tracer
from foreman.providers.base import (
    CallOptions,
    LLMProvider,
    Message,
    ModelTier,
    ProviderCapabilities,
    ProviderResponse,
    StepKind,
    ToolSchema,
    estimate_tokens,
)
from foreman.providers.cache import Request, ResponseCache
from foreman.providers.cost import CostRecord, Spending
from foreman.providers.structured import parse_model, with_schema
from foreman.providers.vendor import ModelRefused, NoAnswer, Vendor
from foreman.utils.clock import Clock, SystemClock
from foreman.utils.retry import BreakerState, CircuitBreaker, RetryPolicy, retry_async

__all__ = ["JUDGEMENT", "Router", "tier_for"]

#: Steps whose answer cannot be checked by code, so the quality of the model is the
#: quality of the answer.
JUDGEMENT = frozenset({StepKind.PLAN, StepKind.CHECK, StepKind.DRAFT, StepKind.JUDGE})

#: With less than this share of the run's budget left, the large model is out of reach.
RESERVE = Decimal("0.2")


def tier_for(options: CallOptions, *, large_above: Decimal) -> ModelTier:
    """What the step deserves. Budget has its own say, later."""
    judgement = options.step in JUDGEMENT if options.judgement is None else options.judgement
    if judgement or options.value_at_risk > large_above:
        return ModelTier.LARGE
    if options.failed_validations >= 2:
        # Two misses from a small model predict a third. Change the model, not the attempt.
        return ModelTier.LARGE
    return ModelTier.SMALL


class Router:
    """An :class:`LLMProvider` made of others, tried in order."""

    name = "router"
    tier = ModelTier.LARGE

    def __init__(
        self,
        small: Sequence[Vendor],
        large: Sequence[Vendor],
        spending: Spending,
        *,
        tracer: Tracer | None = None,
        controls: Controls | None = None,
        cache: ResponseCache | None = None,
        clock: Clock | None = None,
        large_above: Decimal = Decimal(10_000),
        reserve_cents: Decimal = Decimal(2),
        stopped: bool = False,
        retry: RetryPolicy | None = None,
        concurrency: int = 4,
        rng: random.Random | None = None,
    ) -> None:
        if not any(provider.local for provider in small):
            raise ValueError(
                "tier_small needs a local provider (ollama or mock). Documents from outside "
                "are read on this machine only, and it is also what is left when a hosted "
                "provider is down or the budget is spent."
            )
        self._small, self._large = list(small), list(large)
        self._spending = spending
        self._tracer = tracer
        self._controls = controls
        self._cache = cache
        self._clock = clock or SystemClock()
        self._large_above = large_above
        self._reserve = reserve_cents
        self._stopped = stopped
        self._retry = retry or RetryPolicy(max_attempts=3, base_seconds=0.5)
        self._rng = rng
        self._order = [*self._small, *self._large]
        every = {_label(p): p for p in self._order}
        self._breakers = {
            label: CircuitBreaker(label, failure_threshold=3, busy_is_down=True, clock=self._clock)
            for label in every
        }
        self._places = {label: asyncio.Semaphore(concurrency) for label in every}
        self.model_id = " > ".join(every)
        self.capabilities = ProviderCapabilities(
            tools=any(p.capabilities.tools for p in every.values()),
            # Asked for in words, where a provider cannot promise it.
            structured_output=True,
            json_mode=True,
            streaming=False,
            prompt_caching=any(p.capabilities.prompt_caching for p in every.values()),
            reports_cost=True,
            max_context=max(p.capabilities.max_context for p in every.values()),
        )

    def each(self) -> list[LLMProvider]:
        """Every model on its own, for asking all of them the same thing."""
        return [_Only(self, p) for p in {_label(p): p for p in self._order}.values()]

    @property
    def health(self) -> dict[str, BreakerState]:
        return {label: breaker.state for label, breaker in self._breakers.items()}

    async def complete(
        self,
        messages: list[Message],
        *,
        tools: list[ToolSchema] | None = None,
        response_model: type[BaseModel] | None = None,
        options: CallOptions,
    ) -> ProviderResponse:
        if self._stopped:
            raise BudgetExceeded(
                "every model is switched off", limit_cents=0, spent_cents=0, scope="global_daily"
            )
        needed = tier_for(options, large_above=self._large_above)
        chain, short = await self._chain(needed, options)
        first, missed = chain[0], [short] if short else []
        over: BudgetExceeded | None = None
        spent: list[Decimal] = []
        size = _size(messages, tools or [], response_model)
        for provider in chain:
            why = await self._unfit(provider, tools, options, size)
            if why is None:
                try:
                    answer = await self._ask(
                        provider, messages, tools or [], response_model, options, size, spent
                    )
                except ForemanError as exc:
                    over = exc if isinstance(exc, BudgetExceeded) else over
                    why = str(exc) or type(exc).__name__
                else:
                    lesser = needed is ModelTier.LARGE and provider in self._small
                    retreat = provider is not first and provider.local and not first.local
                    return answer.model_copy(
                        update={
                            # What failed on the way was paid for too.
                            "cost_cents": answer.cost_cents + sum(spent, Decimal(0)),
                            "fallback_from": None if provider is first else _label(first),
                            "degraded": f"{_label(provider)} answered: {'; '.join(missed)}"
                            if missed and (lesser or retreat)
                            else None,
                        }
                    )
            missed.append(f"{_label(provider)} {why}")
            self._note(options, provider, why)
        if over is not None:
            raise over
        raise TransientError("no model could answer: " + "; ".join(missed))

    async def _chain(
        self, needed: ModelTier, options: CallOptions
    ) -> tuple[list[Vendor], str | None]:
        """Who to try, in order. A large step ends at the small models, not at nothing."""
        if needed is ModelTier.SMALL:
            return self._small, None
        if not self._large:
            return self._small, "no large model has a key"
        large = {_label(p) for p in self._large}
        rest = [p for p in self._small if _label(p) not in large]
        paid = any(not p.price.free for p in self._large)
        if paid and await self._spending.left(options) < self._reserve:
            # Careful work with a lesser model beats none at all.
            return self._small, "the budget is nearly spent"
        return [*self._large, *rest], None

    async def _unfit(
        self,
        provider: Vendor,
        tools: list[ToolSchema] | None,
        options: CallOptions,
        size: int,
    ) -> str | None:
        """Why this provider cannot take this step, or ``None``."""
        if not provider.local:
            if options.sensitive:
                return "may not see this content, because it is not on this machine"
            if self._controls and await self._controls.is_off(HOSTED):
                return "is switched off, like every hosted model"
        if tools and not provider.capabilities.tools:
            return "cannot call tools"
        if size + options.max_output_tokens > provider.capabilities.max_context:
            return f"cannot hold a prompt of about {size} tokens"
        return None

    async def _ask(
        self,
        provider: Vendor,
        messages: list[Message],
        tools: list[ToolSchema],
        response_model: type[BaseModel] | None,
        options: CallOptions,
        size: int,
        spent: list[Decimal],
    ) -> ProviderResponse:
        if response_model and not provider.capabilities.structured_output:
            messages = with_schema(messages, response_model)
        request = None
        if self._cache and provider.tier is not ModelTier.MOCK and self._cache.applies(options):
            request = Request.of(_label(provider), messages, tools, response_model, options)
            if hit := await self._cache.get(request):
                return hit

        async def once() -> ProviderResponse:
            return await self._once(provider, messages, tools, response_model, options, size, spent)

        async with self._places[_label(provider)]:
            answer = await retry_async(
                # Silence may have been paid for. Asking again would pay for it twice.
                once,
                policy=self._retry,
                clock=self._clock,
                rng=self._rng,
                never=NoAnswer,
            )
        if self._cache and request and _sound(answer, response_model):
            await self._cache.put(request, answer)
        return answer

    async def _once(
        self,
        provider: Vendor,
        messages: list[Message],
        tools: list[ToolSchema],
        response_model: type[BaseModel] | None,
        options: CallOptions,
        size: int,
        spent: list[Decimal],
    ) -> ProviderResponse:
        """One attempt: money set aside, the call, and what it really cost."""
        price = provider.price
        most = price.at_most(size, options.max_output_tokens)
        hold = None if price.free else await self._spending.hold(options, most)
        record = CostRecord(
            at=self._clock.now(),
            run_id=options.run_id,
            tenant_id=options.tenant_id,
            step=options.step,
            provider=provider.name,
            model=provider.model_id,
            tier=provider.tier,
        )

        async def settle(outcome: str, cost: Decimal, **known: object) -> None:
            await self._spending.settle(
                hold, record.model_copy(update={"outcome": outcome, "cost_cents": cost, **known})
            )
            if outcome != "ok":
                spent.append(cost)

        started = self._clock.monotonic()
        try:
            answer = await self._breakers[_label(provider)].call(
                lambda: provider.complete(
                    messages,
                    tools=tools or None,
                    response_model=response_model,
                    options=options,
                )
            )
        except ModelRefused as exc:
            await settle("refused", price.cost(exc.usage))
            raise
        except (NoAnswer, asyncio.CancelledError):
            # It may have been worked on, and billed. Nobody will say, so assume it was.
            waited = round((self._clock.monotonic() - started) * 1000)
            await settle("no answer", most, latency_ms=waited)
            raise
        except Exception as exc:
            await settle(type(exc).__name__, Decimal(0))
            raise
        await settle(
            "ok",
            answer.cost_cents,
            model=answer.model,
            input_tokens=answer.usage.input_tokens,
            output_tokens=answer.usage.output_tokens,
            cached_tokens=answer.usage.cached_tokens,
            latency_ms=answer.latency_ms,
        )
        return answer

    def _note(self, options: CallOptions, provider: Vendor, why: str) -> None:
        if self._tracer is not None:
            self._tracer.event(
                SpanKind.ROUTING,
                "fallback",
                step=options.step,
                fallback_from=_label(provider),
                reason=why,
            )


class _Only:
    """One of the router's models, with the same budget and the same books."""

    def __init__(self, router: Router, provider: Vendor) -> None:
        self._router = router
        self._provider = provider
        self.name = provider.name
        self.model_id = provider.model_id
        self.tier = provider.tier
        self.capabilities = provider.capabilities

    async def complete(
        self,
        messages: list[Message],
        *,
        tools: list[ToolSchema] | None = None,
        response_model: type[BaseModel] | None = None,
        options: CallOptions,
    ) -> ProviderResponse:
        size = _size(messages, tools or [], response_model)
        return await self._router._ask(
            self._provider, messages, tools or [], response_model, options, size, []
        )


def _label(provider: Vendor) -> str:
    return f"{provider.name}/{provider.model_id}"


def _pieces(
    messages: list[Message], tools: list[ToolSchema], response_model: type[BaseModel] | None
) -> Iterator[str]:
    yield from (m.content for m in messages)
    yield from (dumps(t.model_dump()) for t in tools)
    if response_model:
        yield dumps(response_model.model_json_schema())


def _size(
    messages: list[Message], tools: list[ToolSchema], response_model: type[BaseModel] | None
) -> int:
    """Everything that is sent, in tokens, guessed high."""
    return sum(estimate_tokens(piece) for piece in _pieces(messages, tools, response_model))


def _sound(answer: ProviderResponse, response_model: type[BaseModel] | None) -> bool:
    """Whether an answer is worth giving again. One that failed would only fail again."""
    if answer.finish_reason not in ("stop", "tool_calls"):
        return False
    if response_model is None:
        return True
    with suppress(ValidationError, ValueError):
        parse_model(answer.content, response_model)
        return True
    return False
