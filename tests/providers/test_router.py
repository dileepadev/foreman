"""Which model is asked, who is asked next, and what is said about it."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AbstractContextManager
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import BaseModel

from foreman.core.errors import BudgetExceeded, PermanentError, TransientError
from foreman.governance.controls import HOSTED, Controls
from foreman.obs.tracing import MemorySink, SpanKind, Tracer
from foreman.providers.base import (
    CallOptions,
    Message,
    ModelTier,
    ProviderCapabilities,
    ProviderResponse,
    StepKind,
    ToolSchema,
    Usage,
)
from foreman.providers.cache import ResponseCache
from foreman.providers.cost import FREE, Price, Spending
from foreman.providers.mock import HashEmbedder
from foreman.providers.router import Router, tier_for
from foreman.providers.structured import complete_structured
from foreman.providers.vendor import ModelRefused, NoAnswer
from foreman.utils.clock import FakeClock
from foreman.utils.retry import BreakerState
from foreman.utils.sqlite import Database

#: One token in or out is one hundredth of a cent, so the sums can be read.
PAID = Price(input=Decimal(100), output=Decimal(100), context=100_000)
ASK = [Message(role="user", content="How many?")]
TOOL = ToolSchema(name="confirm", description="Confirm.", input_schema={"type": "object"})

Behaviour = Callable[[int], str]


class Fake:
    """A provider that does what it is told, and remembers being asked."""

    def __init__(
        self,
        name: str,
        tier: ModelTier = ModelTier.SMALL,
        *,
        price: Price = PAID,
        local: bool = False,
        does: Behaviour | None = None,
        tools: bool = True,
        structured: bool = True,
        context: int = 100_000,
    ) -> None:
        self.name, self.model_id, self.tier = name, "m", tier
        self.price, self.local = price, local
        self.capabilities = ProviderCapabilities(
            tools=tools,
            structured_output=structured,
            json_mode=False,
            streaming=False,
            prompt_caching=False,
            reports_cost=False,
            max_context=context,
        )
        self.does = does or (lambda n: "ok")
        self.asked: list[list[Message]] = []

    async def complete(
        self,
        messages: list[Message],
        *,
        tools: list[ToolSchema] | None = None,
        response_model: type[BaseModel] | None = None,
        options: CallOptions,
    ) -> ProviderResponse:
        self.asked.append(messages)
        usage = Usage(input_tokens=50, output_tokens=50)
        said = self.does(len(self.asked))
        match said:
            case "down":
                raise TransientError(f"{self.name} is down")
            case "silent":
                raise NoAnswer("nothing came back")
            case "refuse":
                raise ModelRefused("no", usage)
            case "bad request":
                raise PermanentError("bad request")
        return ProviderResponse(
            content=said,
            usage=usage,
            provider=self.name,
            model="m-exact",
            tier=self.tier,
            cost_cents=Decimal(0) if self.price.free else self.price.cost(usage),
        )


def here(does: Behaviour | None = None, **more: object) -> Fake:
    return Fake("local", price=FREE, local=True, does=does, **more)  # type: ignore[arg-type]


def big(does: Behaviour | None = None) -> Fake:
    return Fake("big", ModelTier.LARGE, does=does)


class World:
    def __init__(self, **limits: int) -> None:
        self.clock = FakeClock()
        self.db = Database()
        self.sink = MemorySink()
        self.tracer = Tracer([self.sink], clock=self.clock)
        limits = {"per_run_cents": 1000, "per_day_cents": 5000} | limits
        self.spending = Spending(
            self.db,
            per_run_cents=limits["per_run_cents"],
            per_day_cents=limits["per_day_cents"],
            clock=self.clock,
        )

    def router(self, small: list[Fake], large: list[Fake] | None = None, **more: object) -> Router:
        return Router(
            small,
            large or [],
            self.spending,
            tracer=self.tracer,
            clock=self.clock,
            **more,  # type: ignore[arg-type]
        )

    def running(self) -> AbstractContextManager[object]:
        """Spans are kept for a run. Outside one there is nothing to attach them to."""
        return self.tracer.run("r1", "acme", "test")

    def passed_over(self) -> list[tuple[str, str]]:
        return [
            (s.attributes["fallback_from"], s.attributes["reason"])
            for s in self.sink.spans
            if s.kind is SpanKind.ROUTING
        ]


def about(step: StepKind = StepKind.DECIDE, **more: object) -> CallOptions:
    options = {"step": step, "run_id": "r1", "max_output_tokens": 100} | more
    return CallOptions.model_validate(options)


# --- Which tier --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("options", "tier"),
    [
        (about(StepKind.EXTRACT), ModelTier.SMALL),
        (about(StepKind.DECIDE), ModelTier.SMALL),
        (about(StepKind.DECIDE, judgement=True), ModelTier.LARGE),
        (about(StepKind.JUDGE), ModelTier.LARGE),
        (about(StepKind.JUDGE, judgement=False), ModelTier.SMALL),
        (about(value_at_risk=Decimal(500)), ModelTier.SMALL),
        (about(value_at_risk=Decimal(501)), ModelTier.LARGE),
        (about(failed_validations=1), ModelTier.SMALL),
        (about(failed_validations=2), ModelTier.LARGE),
    ],
)
def test_the_tier_follows_from_the_step(options: CallOptions, tier: ModelTier) -> None:
    assert tier_for(options, large_above=Decimal(500)) is tier


async def test_two_invalid_answers_bring_in_the_larger_model() -> None:
    class Count(BaseModel):
        units: int

    world, small, large = World(), here(lambda n: "a few"), big(lambda n: '{"units": 7}')
    found = await complete_structured(
        world.router([small], [large]), ASK, Count, options=about(StepKind.EXTRACT)
    )
    assert found.units == 7
    assert (len(small.asked), len(large.asked)) == (2, 1)


# --- Who serves it -----------------------------------------------------------------------


async def test_the_first_that_can_answer_does() -> None:
    world, large, small = World(), big(), here()
    answer = await world.router([small], [large]).complete(ASK, options=about(judgement=True))
    assert (answer.provider, answer.fallback_from, answer.degraded) == ("big", None, None)
    assert small.asked == []
    assert world.passed_over() == []


async def test_an_outage_moves_on_and_says_so() -> None:
    world, large, small = World(), big(lambda n: "down"), here()
    router = world.router([small], [large])
    with world.running():
        answer = await router.complete(ASK, options=about(judgement=True))
    assert answer.provider == "local"
    assert answer.fallback_from == "big/m"
    assert answer.degraded == "local/m answered: big/m big is down"
    assert world.passed_over() == [("big/m", "big is down")]
    # It was tried three times, and that is enough to stop trying for a while.
    assert len(large.asked) == 3
    assert router.health["big/m"] is BreakerState.OPEN
    with world.running():
        await router.complete(ASK, options=about(judgement=True))
    assert len(large.asked) == 3
    assert "circuit open" in world.passed_over()[-1][1]


async def test_another_hosted_model_of_the_same_size_is_a_fallback_and_not_a_loss() -> None:
    world = World()
    spare = Fake("spare", ModelTier.LARGE)
    router = world.router([here()], [big(lambda n: "bad request"), spare])
    answer = await router.complete(ASK, options=about(judgement=True))
    assert (answer.provider, answer.fallback_from) == ("spare", "big/m")
    assert answer.degraded is None


@pytest.mark.parametrize("trouble", ["refuse", "bad request", "silent"])
async def test_what_will_not_change_is_not_asked_twice(trouble: str) -> None:
    world, large = World(), big(lambda n: trouble)
    answer = await world.router([here()], [large]).complete(ASK, options=about(judgement=True))
    assert answer.provider == "local"
    assert len(large.asked) == 1


async def test_raw_documents_are_read_here_whatever_the_chain_says() -> None:
    world, hosted, local = World(), Fake("hosted"), here()
    with world.running():
        answer = await world.router([hosted, local]).complete(
            ASK, options=about(StepKind.EXTRACT, sensitive=True)
        )
    assert answer.provider == "local"
    assert hosted.asked == []
    assert "not on this machine" in world.passed_over()[0][1]


async def test_a_repeated_failure_does_not_send_a_document_away_either() -> None:
    world, large = World(), big()
    options = about(StepKind.EXTRACT, sensitive=True, failed_validations=2)
    assert (await world.router([here()], [large]).complete(ASK, options=options)).content == "ok"
    assert large.asked == []


def test_a_chain_with_nothing_local_is_refused_at_the_start() -> None:
    with pytest.raises(ValueError, match="needs a local provider"):
        World().router([Fake("hosted")])


async def test_a_step_goes_to_a_model_that_can_do_it() -> None:
    world = World()
    mute, narrow = here(tools=False), Fake("narrow", local=True, price=FREE, context=50)
    able = Fake("able", local=True, price=FREE)
    long = [Message(role="user", content="x" * 900)]
    with world.running():
        answer = await world.router([mute, narrow, able]).complete(
            long, tools=[TOOL], options=about()
        )
    assert answer.provider == "able"
    assert [why.split(" of ")[0] for _, why in world.passed_over()] == [
        "cannot call tools",
        "cannot hold a prompt",
    ]


async def test_a_model_without_schemas_is_asked_in_words() -> None:
    class Count(BaseModel):
        units: int

    world, plain = World(), here(lambda n: '```json\n{"units": 3}\n```', structured=False)
    found = await complete_structured(
        world.router([plain]), ASK, Count, options=about(StepKind.EXTRACT)
    )
    assert found.units == 3
    assert "matches this schema" in plain.asked[0][-1].content


async def test_an_operator_can_keep_everything_on_this_machine() -> None:
    world, large = World(), big()
    controls = Controls(world.db, clock=world.clock)
    router = world.router([here()], [large], controls=controls)
    await controls.disable(HOSTED, "ops")
    answer = await router.complete(ASK, options=about(judgement=True))
    assert (answer.provider, large.asked) == ("local", [])
    assert answer.degraded
    await controls.enable(HOSTED, "ops")
    assert (await router.complete(ASK, options=about(judgement=True))).provider == "big"


async def test_the_kill_switch_stops_every_model() -> None:
    local = here()
    with pytest.raises(BudgetExceeded, match="switched off"):
        await World().router([local], stopped=True).complete(ASK, options=about())
    assert local.asked == []


async def test_when_nobody_answers_every_reason_is_given() -> None:
    world = World()
    router = world.router([here(lambda n: "down")], [big(lambda n: "bad request")])
    with pytest.raises(TransientError, match="big/m bad request; local/m local is down"):
        await router.complete(ASK, options=about(judgement=True))


# --- What it costs -----------------------------------------------------------------------


async def test_every_attempt_is_on_the_books() -> None:
    world = World()
    large = big(lambda n: "down" if n == 1 else "ok")
    await world.router([here()], [large]).complete(ASK, options=about(judgement=True))
    records = await world.spending.records("r1")
    assert [r.outcome for r in records] == ["TransientError", "ok"]
    assert [r.cost_cents for r in records] == [0, 1]
    assert records[1].model == "m-exact"


async def test_a_refusal_and_a_silence_are_paid_for_by_the_run() -> None:
    world = World()
    chain = [big(lambda n: "refuse"), Fake("second", ModelTier.LARGE, does=lambda n: "silent")]
    answer = await world.router([here()], chain).complete(ASK, options=about(judgement=True))
    refused, silent, _ = await world.spending.records("r1")
    assert (refused.outcome, refused.cost_cents) == ("refused", Decimal(1))
    # Nobody said what the silence cost, so it counts as the most it could have.
    assert silent.outcome == "no answer"
    assert silent.cost_cents > 1
    assert answer.cost_cents == refused.cost_cents + silent.cost_cents


async def test_a_run_that_is_nearly_spent_is_given_the_small_model() -> None:
    world, large = World(per_run_cents=10), big()
    router = world.router([here()], [large], reserve_cents=Decimal("9.5"))
    assert (await router.complete(ASK, options=about(judgement=True))).provider == "big"
    answer = await router.complete(ASK, options=about(judgement=True))
    assert answer.provider == "local"
    assert answer.degraded == "local/m answered: the budget is nearly spent"
    assert answer.fallback_from is None


async def test_a_call_that_could_cost_too_much_is_not_made() -> None:
    world, large = World(per_run_cents=1), big()
    with world.running():
        answer = await world.router([here()], [large], reserve_cents=Decimal(0)).complete(
            ASK, options=about(judgement=True)
        )
    assert (answer.provider, large.asked) == ("local", [])
    assert "may cost" in world.passed_over()[0][1]


async def test_with_nothing_free_left_a_spent_budget_ends_the_run() -> None:
    world = World(per_run_cents=1)
    router = world.router([here(lambda n: "down")], [big()], reserve_cents=Decimal(0))
    with pytest.raises(BudgetExceeded) as caught:
        await router.complete(ASK, options=about(judgement=True))
    assert caught.value.scope == "run"


async def test_the_day_has_a_limit_that_all_runs_share() -> None:
    world, large = World(per_run_cents=50, per_day_cents=2), big()
    router = world.router([here()], [large], reserve_cents=Decimal(0))
    served = [
        (await router.complete(ASK, options=about(judgement=True, run_id=f"r{i}"))).provider
        for i in range(3)
    ]
    assert served[0] == "big"
    assert served[-1] == "local"
    world.clock.advance(86_400)
    again = await router.complete(ASK, options=about(judgement=True, run_id="tomorrow"))
    assert again.provider == "big"


async def test_calls_made_together_cannot_spend_the_same_money() -> None:
    world, large = World(per_run_cents=4), big()
    router = world.router([here()], [large], reserve_cents=Decimal(0))
    answers = await asyncio.gather(
        *(router.complete(ASK, options=about(judgement=True)) for _ in range(6))
    )
    paid = sum(a.cost_cents for a in answers)
    assert paid <= 4
    assert {a.provider for a in answers} == {"big", "local"}


async def test_a_call_that_is_cancelled_gives_its_money_back_to_nobody() -> None:
    world = World(per_run_cents=100)
    started = asyncio.Event()

    class Slow(Fake):
        async def complete(self, *args: object, **kwargs: object) -> ProviderResponse:
            started.set()
            await asyncio.sleep(60)
            raise AssertionError

    router = world.router([here()], [Slow("slow", ModelTier.LARGE)])
    task = asyncio.create_task(router.complete(ASK, options=about(judgement=True)))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    (record,) = await world.spending.records("r1")
    assert record.outcome == "no answer"
    assert record.cost_cents > 0
    # It is on the books once, and no longer held as well.
    assert await world.spending.left(about()) == 100 - record.cost_cents


# --- Not paying twice --------------------------------------------------------------------


async def test_the_same_question_is_answered_once_an_hour() -> None:
    world, large = World(), big()
    cache = ResponseCache(world.db, clock=world.clock)
    router = world.router([here()], [large], cache=cache)
    first = await router.complete(ASK, options=about(judgement=True))
    again = await router.complete(ASK, options=about(judgement=True, run_id="r2"))
    assert (first.cache_hit, again.cache_hit) == (None, "exact")
    assert again.content == "ok"
    assert again.cost_cents == again.usage.total == 0
    # Another tenant's answer is another tenant's.
    other = await router.complete(ASK, options=about(judgement=True, tenant_id="other"))
    assert other.cache_hit is None
    world.clock.advance(3601)
    assert (await router.complete(ASK, options=about(judgement=True))).cache_hit is None


async def test_an_answer_that_did_not_validate_is_not_kept() -> None:
    class Count(BaseModel):
        units: int

    world, local = World(), here(lambda n: "a few" if n == 1 else '{"units": 1}')
    router = world.router([local], cache=ResponseCache(world.db, clock=world.clock))
    for expected in (None, None, "exact"):
        answer = await router.complete(ASK, response_model=Count, options=about())
        assert answer.cache_hit == expected


async def test_a_canary_always_asks() -> None:
    world, local = World(), here()
    router = world.router([local], cache=ResponseCache(world.db, clock=world.clock))
    for _ in range(2):
        await router.complete(ASK, options=about(StepKind.CANARY))
    assert len(local.asked) == 2


def explain(question: str, **more: object) -> tuple[list[Message], CallOptions]:
    messages = [Message(role="user", content=f"PASSAGES: terms of CONTRACT-1\n\n{question}")]
    options = about(StepKind.ANSWER, **({"question": question, "feeds_write": False} | more))
    return messages, options


async def test_a_question_asked_in_other_words_may_be_answered_from_memory() -> None:
    world, local = World(), here()
    cache = ResponseCache(world.db, clock=world.clock, embedder=HashEmbedder())
    router = world.router([local], cache=cache)

    async def ask(question: str, **more: object) -> str | None:
        messages, options = explain(question, **more)
        return (await router.complete(messages, options=options)).cache_hit

    assert await ask("What is the late delivery penalty for WDG-003-A?") is None
    assert await ask("what is the late delivery penalty for WDG-003-A") == "semantic"
    # One character apart, and a different part.
    assert await ask("What is the late delivery penalty for WDG-003-B?") is None
    # The same words, for something that will be acted on.
    assert await ask("WHAT is the late delivery penalty for WDG-003-A?", feeds_write=True) is None


async def test_the_semantic_cache_is_off_unless_asked_for() -> None:
    world = World()
    router = world.router([here()], cache=ResponseCache(world.db, clock=world.clock))
    for question in ("What is the penalty?", "what is the penalty"):
        messages, options = explain(question)
        assert (await router.complete(messages, options=options)).cache_hit is None


async def test_the_cache_forgets_what_it_is_told_to(tmp_path: Path) -> None:
    world, local = World(), here(lambda n: "SUP-7 pays 2% per week")
    cache = ResponseCache(Database(tmp_path / "c.db"), clock=world.clock)
    await world.router([local], cache=cache).complete(ASK, options=about(tenant_id="acme"))
    assert await cache.mentions_entity("acme", "SUP-7")
    assert await cache.erase_entity("other", "SUP-7") == 0
    assert await cache.erase_entity("acme", "SUP-7") == 1
    assert not await cache.mentions_entity("acme", "SUP-7")


async def test_each_model_can_be_asked_alone_on_the_same_books() -> None:
    world, large = World(), big()
    alone = world.router([here()], [large]).each()
    assert [m.name for m in alone] == ["local", "big"]
    await alone[1].complete(ASK, options=about(StepKind.CANARY))
    assert len(await world.spending.records("r1")) == 1
