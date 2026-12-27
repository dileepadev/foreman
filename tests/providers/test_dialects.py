"""Where the vendors differ, and what each one must be told."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from pydantic import BaseModel

from foreman.core.errors import PermanentError, TransientError
from foreman.providers.base import CallOptions, Message, ModelTier, StepKind
from foreman.providers.schema import inlined, strict
from foreman.providers.vendor import NoAnswer
from tests.providers.test_contract import ASK, OPTIONS, TOOL, Count
from tests.providers.wire import PRICE, Say, make


async def test_claude_caches_the_stable_part_and_thinks_as_little_as_it_is_told() -> None:
    wire = make("anthropic")
    wire.say = Say(text="ok", prompt=1000, cached=900)
    answer = await wire.provider.complete(ASK, tools=[TOOL], options=OPTIONS)
    (sent,) = wire.sent
    assert sent["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert sent["output_config"] == {"effort": "low"}
    # Room to think comes on top of room to answer.
    assert sent["max_tokens"] == 300 + PRICE.thinking_room
    assert not {"temperature", "tool_choice", "thinking"} & set(sent)
    # The vendor counts what the cache did not cover. The prompt is all of it.
    assert (answer.usage.input_tokens, answer.usage.cached_tokens) == (1000, 900)
    assert answer.cost_cents == (100 * 2 + 900 * Decimal("0.2") + 20 * 10) / Decimal(10_000)


async def test_claude_is_never_sent_an_empty_turn() -> None:
    wire = make("anthropic")
    wire.say = Say(text="ok")
    turns = [*ASK, Message(role="assistant"), Message(role="user", content="Again.")]
    await wire.provider.complete(turns, options=OPTIONS)
    assert all(turn["content"] for turn in wire.sent[0]["messages"])


async def test_openai_keeps_reasoning_off_when_told_so_and_sends_no_temperature() -> None:
    wire = make("openai", price=PRICE.model_copy(update={"effort": "none", "thinking_room": 0}))
    wire.say = Say(text="ok")
    await wire.provider.complete(ASK, tools=[TOOL], options=OPTIONS)
    (sent,) = wire.sent
    assert sent["reasoning_effort"] == "none"
    assert sent["max_completion_tokens"] == 300
    assert "temperature" not in sent


async def test_a_broker_is_given_a_ceiling_and_believed_about_the_cost() -> None:
    wire = make("openrouter", tier=ModelTier.SMALL)
    wire.say = Say(text="ok")
    await wire.provider.complete(ASK, options=OPTIONS)
    terms = wire.sent[0]["provider"]
    assert terms["max_price"] == {"prompt": 2.0, "completion": 10.0}
    assert terms["data_collection"] == "deny"
    assert terms["sort"] == "price"
    assert "sort" not in (await _large_terms())


async def _large_terms() -> dict[str, Any]:
    wire = make("openrouter", tier=ModelTier.LARGE)
    wire.say = Say(text="ok")
    await wire.provider.complete(ASK, options=OPTIONS)
    return dict(wire.sent[0]["provider"])


async def test_what_the_broker_reports_is_recorded_to_the_last_digit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tests.providers.wire as play

    plain = play._openai

    def priced(say: Say) -> dict[str, Any]:
        body = plain(say)
        body["usage"]["cost"] = 0.00123
        return body

    monkeypatch.setattr(play, "_openai", priced)
    wire = make("openrouter")
    wire.say = Say(text="ok")
    answer = await wire.provider.complete(ASK, options=OPTIONS)
    assert answer.cost_cents == Decimal("0.123")


async def test_a_local_model_is_given_its_whole_context_and_told_not_to_ramble() -> None:
    wire = make("ollama")
    wire.say = Say(text="ok")
    await wire.provider.complete(ASK, options=OPTIONS)
    (sent,) = wire.sent
    assert sent["options"]["num_ctx"] == wire.provider.price.context
    assert sent["think"] is False


async def test_a_model_that_is_not_pulled_says_how_to_get_it() -> None:
    wire = make("ollama")
    wire.say = Say(status=404)
    with pytest.raises(PermanentError, match="ollama pull asked-for"):
        await wire.provider.complete(ASK, options=OPTIONS)


@pytest.mark.parametrize(
    ("url", "here"),
    [
        ("http://localhost:11434", True),
        ("http://127.0.0.1:11434", True),
        ("http://ollama:11434", True),
        ("http://192.168.1.20:11434", True),
        ("https://models.example.com", False),
        ("http://8.8.8.8:11434", False),
    ],
)
def test_a_model_server_elsewhere_is_not_local(url: str, here: bool) -> None:
    pytest.importorskip("ollama")
    from foreman.providers.local import stays_here

    assert stays_here(url) is here


def test_a_strict_schema_requires_everything_and_allows_nothing_else() -> None:
    schema = strict(Count)
    assert schema["required"] == ["title", "units", "note"]
    assert schema["additionalProperties"] is False
    assert schema["properties"]["title"] == {"type": "string"}
    assert {"type": "null"} in schema["properties"]["note"]["anyOf"]


def test_references_are_written_out() -> None:
    assert inlined(TOOL.input_schema)["properties"]["line"] == {"type": "string", "maxLength": 9}

    class Tree(BaseModel):
        children: list[Tree]

    with pytest.raises(ValueError, match="contains itself"):
        inlined(Tree.model_json_schema())


async def test_a_slow_model_may_finish_and_a_silent_one_may_not() -> None:
    """On a laptop, eight lines of an order take longer than any limit for one answer."""
    wire = make("ollama")
    text = "one two three four five six seven eight nine ten"
    # Five times the seconds that are asked for: 0.1 for each silence.
    options = CallOptions(step=StepKind.DECIDE, timeout_seconds=0.02)
    wire.say = Say(text=text, pause=0.03)
    assert (await wire.provider.complete(ASK, options=options)).content == text
    wire.say = Say(text=text, pause=0.5)
    with pytest.raises(NoAnswer, match=r"no answer in 0\.1s"):
        await wire.provider.complete(ASK, options=options)


@pytest.mark.parametrize("breaks", ["middle", "error"])
async def test_half_an_answer_is_not_an_answer(breaks: str) -> None:
    wire = make("ollama")
    wire.say = Say(text='{"lines": []}', breaks=breaks)
    with pytest.raises(TransientError, match="stopped in the middle"):
        await wire.provider.complete(ASK, options=CallOptions(step=StepKind.EXTRACT))


async def test_a_call_that_is_not_answered_in_time_is_dropped() -> None:
    wire = make("groq")
    wire.say = Say(text="ok")

    async def forever(*_: object) -> None:
        import asyncio

        await asyncio.sleep(60)

    wire.provider._ask = forever  # type: ignore[assignment,method-assign]
    with pytest.raises(NoAnswer):
        await wire.provider.complete(
            ASK, options=CallOptions(step=StepKind.DECIDE, timeout_seconds=0.01)
        )
