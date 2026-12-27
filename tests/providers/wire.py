"""Vendors, played at the wire. The real SDKs run, and only the network is pretend.

Each vendor here turns one description of an answer into that vendor's own JSON, so the
same tests can be asked of all of them.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from foreman.providers.base import ModelTier
from foreman.providers.cost import FREE, Price
from foreman.providers.vendor import Adapter, Model

httpx2 = pytest.importorskip("httpx2")

KEY = SecretStr("not-a-" + "real-key")
PRICE = Price(
    input=Decimal(2),
    output=Decimal(10),
    cached=Decimal("0.2"),
    context=100_000,
    effort="low",
    thinking_room=500,
)


Body = Callable[["Say"], dict[str, Any]]


@dataclass
class Say:
    """What the vendor will answer, in nobody's dialect."""

    text: str = ""
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    finish: str = "stop"  # stop, tool_calls, length or refusal
    prompt: int = 100
    cached: int = 0
    output: int = 20
    status: int = 200
    headers: dict[str, str] = field(default_factory=dict)
    #: Fails before any answer, "connect" or "timeout". A local model can also stop in the
    #: "middle" of one, or send an "error" there.
    breaks: str = ""
    #: Seconds before each word of a local model.
    pause: float = 0.0


@dataclass
class Wire:
    """One vendor: how to build it, how it answers, and what it was sent."""

    name: str
    provider: Adapter
    say: Say
    sent: list[dict[str, Any]] = field(default_factory=list)
    headers: list[dict[str, str]] = field(default_factory=list)


def _anthropic(say: Say) -> dict[str, Any]:
    blocks: list[dict[str, Any]] = [{"type": "text", "text": say.text}] if say.text else []
    blocks += [
        {"type": "tool_use", "id": f"c{i}", "name": n, "input": a}
        for i, (n, a) in enumerate(say.calls)
    ]
    reasons = {
        "stop": "end_turn",
        "tool_calls": "tool_use",
        "length": "max_tokens",
        "refusal": "refusal",
    }
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "exact-model-1",
        "content": blocks,
        "stop_reason": reasons[say.finish],
        "stop_sequence": None,
        "usage": {
            "input_tokens": say.prompt - say.cached,
            "cache_read_input_tokens": say.cached,
            "cache_creation_input_tokens": 0,
            "output_tokens": say.output,
        },
    }


def _openai(say: Say) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": say.text or None}
    if say.calls:
        message["tool_calls"] = [
            {
                "id": f"c{i}",
                "type": "function",
                "function": {"name": n, "arguments": json.dumps(a)},
            }
            for i, (n, a) in enumerate(say.calls)
        ]
    finish = "content_filter" if say.finish == "refusal" else say.finish
    return {
        "id": "chat_1",
        "object": "chat.completion",
        "created": 1,
        "model": "exact-model-1",
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {
            "prompt_tokens": say.prompt,
            "completion_tokens": say.output,
            "total_tokens": say.prompt + say.output,
            "prompt_tokens_details": {"cached_tokens": say.cached},
        },
    }


def _google(say: Say) -> dict[str, Any]:
    parts: list[dict[str, Any]] = [{"text": say.text}] if say.text else []
    parts += [
        {"functionCall": {"id": f"c{i}", "name": n, "args": a}}
        for i, (n, a) in enumerate(say.calls)
    ]
    reasons = {"stop": "STOP", "tool_calls": "STOP", "length": "MAX_TOKENS", "refusal": "SAFETY"}
    return {
        "candidates": [
            {"content": {"role": "model", "parts": parts}, "finishReason": reasons[say.finish]}
        ],
        "modelVersion": "exact-model-1",
        "usageMetadata": {
            "promptTokenCount": say.prompt,
            "candidatesTokenCount": say.output - 5,
            "thoughtsTokenCount": 5,
            "cachedContentTokenCount": say.cached,
        },
    }


def _ollama(say: Say) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": say.text}
    if say.calls:
        message["tool_calls"] = [{"function": {"name": n, "arguments": a}} for n, a in say.calls]
    return {
        "model": "exact-model-1",
        "created_at": "2026-05-04T09:00:00Z",
        "message": message,
        "done": True,
        "done_reason": "length" if say.finish == "length" else "stop",
        "prompt_eval_count": say.prompt,
        "eval_count": say.output,
    }


class _Pieces(httpx.AsyncByteStream):
    """Ollama's answer as it is written: a line of JSON for each word, and then the totals."""

    def __init__(self, whole: dict[str, Any], say: Say) -> None:
        self._whole, self._say = whole, say

    async def __aiter__(self) -> AsyncIterator[bytes]:
        message = self._whole["message"]
        part = {"model": self._whole["model"], "done": False}
        words = re.findall(r"\S+\s*|\s+", message["content"]) or [""]
        for word in words:
            await asyncio.sleep(self._say.pause)
            yield _line(part | {"message": {"role": "assistant", "content": word}})
        if self._say.breaks == "middle":
            return
        if self._say.breaks == "error":
            yield _line({"error": "the runner stopped"})
            return
        for call in message.get("tool_calls", []):
            yield _line(part | {"message": message | {"content": "", "tool_calls": [call]}})
        yield _line(self._whole | {"message": {"role": "assistant", "content": ""}})


def _line(value: dict[str, Any]) -> bytes:
    return json.dumps(value).encode() + b"\n"


def _handler(wire: Callable[[], Wire], library: Any, answer: Body) -> Any:
    def handle(request: Any) -> Any:
        w = wire()
        w.sent.append(json.loads(request.content))
        w.headers.append(dict(request.headers))
        if w.say.breaks == "connect":
            raise library.ConnectError("no route", request=request)
        if w.say.breaks == "timeout":
            raise library.ReadTimeout("silence", request=request)
        if w.say.status != 200:
            said = f"it said no to {KEY.get_secret_value()}"
            nested = {"message": said, "code": w.say.status}
            body = {"error": said if w.name == "ollama" else nested}
            return library.Response(w.say.status, json=body, headers=w.say.headers)
        if w.name == "ollama":
            return library.Response(200, stream=_Pieces(answer(w.say), w.say))
        return library.Response(200, json=answer(w.say))

    return library.MockTransport(handle)


def make(name: str, *, price: Price = PRICE, tier: ModelTier = ModelTier.LARGE) -> Wire:
    model = Model(model_id="asked-for", tier=tier, price=price)
    wire: Wire

    def current() -> Wire:
        return wire

    if name == "anthropic":
        pytest.importorskip("anthropic")
        from foreman.providers.anthropic import AnthropicProvider

        client = httpx2.AsyncClient(transport=_handler(current, httpx2, _anthropic))
        wire = Wire(name, AnthropicProvider(model, KEY, http_client=client), Say())
    elif name == "google":
        pytest.importorskip("google.genai")
        from foreman.providers.google import GoogleProvider

        plain = httpx.AsyncClient(transport=_handler(current, httpx, _google))
        wire = Wire(name, GoogleProvider(model, KEY, http_client=plain), Say())
    elif name == "ollama":
        pytest.importorskip("ollama")
        from foreman.providers.local import OllamaProvider

        model = model.model_copy(update={"price": FREE})
        transport = _handler(current, httpx, _ollama)
        wire = Wire(
            name, OllamaProvider(model, "http://localhost:11434", transport=transport), Say()
        )
    else:
        pytest.importorskip("openai")
        from foreman.providers.openai_compat import OpenAICompatible

        client = httpx2.AsyncClient(transport=_handler(current, httpx2, _openai))
        wire = Wire(name, OpenAICompatible(name, model, KEY, http_client=client), Say())
    return wire
