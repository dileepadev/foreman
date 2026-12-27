"""What every provider must do, asked of every provider.

Each one passes these or it is not a provider. See ``docs/models.md`` section 1.
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest
from pydantic import BaseModel

from foreman.core.errors import AuthExpired, PermanentError, TransientError
from foreman.eval.judge import Scorecard
from foreman.providers.base import CallOptions, Message, StepKind, ToolSchema
from foreman.providers.structured import complete_structured
from foreman.providers.vendor import ModelRefused, NoAnswer
from foreman.runtime.patterns.plan_execute import Plan
from foreman.runtime.steps import ExtractedConfirmation
from tests.providers.wire import KEY, Say, Wire, make

VENDORS = ["anthropic", "openai", "groq", "openrouter", "google", "ollama"]

ASK = [
    Message(role="system", content="You are careful.", cache_boundary=True),
    Message(role="user", content="How many?"),
]
OPTIONS = CallOptions(step=StepKind.DECIDE, max_output_tokens=300)
TOOL = ToolSchema(
    name="confirm",
    description="Confirm a line.",
    input_schema={
        "type": "object",
        "properties": {"line": {"$ref": "#/$defs/Line"}, "price": {"type": "string"}},
        "required": ["line"],
        "$defs": {"Line": {"type": "string", "maxLength": 9}},
    },
)


class Count(BaseModel):
    title: str
    units: int
    note: str | None = None


@pytest.fixture(params=VENDORS)
def wire(request: pytest.FixtureRequest) -> Wire:
    return make(request.param)


async def test_an_answer_comes_back_with_what_it_took(wire: Wire) -> None:
    wire.say = Say(text="Seven.", prompt=100, output=20)
    answer = await wire.provider.complete(ASK, options=OPTIONS)
    assert answer.content == "Seven."
    assert (answer.usage.input_tokens, answer.usage.output_tokens) == (100, 20)
    assert (answer.provider, answer.finish_reason) == (wire.name, "stop")
    # The name that answered, which is not always the name that was asked for.
    assert answer.model == "exact-model-1"
    free = wire.provider.price.free
    assert answer.cost_cents == (0 if free else Decimal("0.04"))


async def test_the_words_arrive(wire: Wire) -> None:
    wire.say = Say(text="ok")
    await wire.provider.complete(ASK, options=OPTIONS)
    sent = json.dumps(wire.sent[0])
    assert "You are careful." in sent
    assert "How many?" in sent


async def test_a_tool_call_is_a_proposal_with_exact_numbers(wire: Wire) -> None:
    wire.say = Say(calls=[("confirm", {"line": "L1", "price": 12.1})], finish="tool_calls")
    answer = await wire.provider.complete(ASK, tools=[TOOL], options=OPTIONS)
    (call,) = answer.tool_calls
    assert (call.name, answer.finish_reason) == ("confirm", "tool_calls")
    assert call.arguments == {"line": "L1", "price": Decimal("12.1")}
    assert isinstance(call.arguments["price"], Decimal)
    assert "Confirm a line." in json.dumps(wire.sent[0])


async def test_half_a_tool_call_is_no_tool_call(wire: Wire) -> None:
    wire.say = Say(calls=[("confirm", {"line": "L1"})], finish="length")
    answer = await wire.provider.complete(ASK, tools=[TOOL], options=OPTIONS)
    assert answer.finish_reason == "length"
    assert answer.tool_calls == []


async def test_a_typed_answer_is_asked_for_and_checked(wire: Wire) -> None:
    wire.say = Say(text='{"title": "bolts", "units": 7, "note": null}')
    found = await complete_structured(wire.provider, ASK, Count, options=OPTIONS)
    assert (found.title, found.units, found.note) == ("bolts", 7, None)
    sent = json.dumps(wire.sent[0])
    # The fields are named to the model, including one that is called like a keyword.
    assert '"title"' in sent
    # None of them may be left out. A model that found no note has to say so, because a
    # small one that may skip a field does, even when the document answers it.
    assert '["title", "units", "note"]' in sent


@pytest.mark.parametrize("shape", [ExtractedConfirmation, Plan, Scorecard])
async def test_the_shapes_we_ask_for_can_be_said_to_every_vendor(
    wire: Wire, shape: type[BaseModel]
) -> None:
    wire.say = Say(text="{}")
    await wire.provider.complete(ASK, response_model=shape, options=OPTIONS)
    assert all(name in json.dumps(wire.sent[0]) for name in shape.model_fields)


async def test_a_refusal_is_not_an_answer_and_was_paid_for(wire: Wire) -> None:
    if wire.name == "ollama":
        pytest.skip("a local model has no classifier in front of it")
    wire.say = Say(text="I cannot", finish="refusal", prompt=100, output=20)
    with pytest.raises(ModelRefused) as caught:
        await wire.provider.complete(ASK, options=OPTIONS)
    assert caught.value.usage.input_tokens == 100


@pytest.mark.parametrize("status", [429, 500, 503])
async def test_trouble_that_may_pass(wire: Wire, status: int) -> None:
    wire.say = Say(status=status, headers={"retry-after": "7"})
    with pytest.raises(TransientError) as caught:
        await wire.provider.complete(ASK, options=OPTIONS)
    if wire.name != "ollama":
        assert caught.value.retry_after_seconds == 7
    # Asking again is the router's decision, because it is the router's money.
    assert len(wire.sent) == 1


async def test_trouble_that_will_not(wire: Wire) -> None:
    wire.say = Say(status=400)
    with pytest.raises(PermanentError):
        await wire.provider.complete(ASK, options=OPTIONS)


async def test_a_refused_key_is_never_repeated(wire: Wire) -> None:
    wire.say = Say(status=401)
    with pytest.raises(AuthExpired) as caught:
        await wire.provider.complete(ASK, options=OPTIONS)
    assert KEY.get_secret_value() not in str(caught.value)


async def test_silence_and_no_route_are_told_apart(wire: Wire) -> None:
    wire.say = Say(breaks="connect")
    with pytest.raises(TransientError) as caught:
        await wire.provider.complete(ASK, options=OPTIONS)
    assert not isinstance(caught.value, NoAnswer)
    wire.say = Say(breaks="timeout")
    with pytest.raises(NoAnswer):  # It may have been worked on, so it may be billed.
        await wire.provider.complete(ASK, options=OPTIONS)
