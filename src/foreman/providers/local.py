"""Models on this machine, through Ollama. Nothing they are shown leaves it.

Its own API and not the compatible one, for two settings only it has: whether the model
thinks aloud first, and how much context it is given.
"""

from __future__ import annotations

import asyncio
import ipaddress
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel

from foreman.core.errors import ForemanError, PermanentError, TransientError
from foreman.models.agent_state import ToolCall
from foreman.providers.base import (
    CallOptions,
    Message,
    ProviderCapabilities,
    ToolSchema,
    Usage,
)
from foreman.providers.schema import inlined, strict
from foreman.providers.vendor import (
    Adapter,
    Answer,
    Model,
    NoAnswer,
    arguments_of,
    http_failure,
    sdk,
)
from foreman.utils.clock import Clock

__all__ = ["OllamaEmbedder", "OllamaProvider", "stays_here"]


def stays_here(url: str) -> bool:
    """Whether an address is this machine, or the network it is on.

    A model server somewhere else is a third party, however it is spelled.
    """
    host = urlsplit(url).hostname or ""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        # A name with no dot is a container next to this one, or this machine.
        return "." not in host or host.endswith((".localhost", ".internal"))
    return address.is_loopback or address.is_private


async def each_within(pieces: AsyncIterator[Any], seconds: float) -> AsyncIterator[Any]:
    """Every piece, as long as none of them takes longer than this to arrive."""
    while True:
        async with asyncio.timeout(seconds):
            try:
                piece = await anext(pieces)
            except StopAsyncIteration:
                return
        yield piece


class OllamaProvider(Adapter):
    name = "ollama"
    #: A laptop may read for minutes before the first word. After that, eight lines of an
    #: order take it five more. So the limit is for a silence, and never for a long answer:
    #: how long that can get is limited by its tokens.
    patience = 5.0
    piecemeal = True

    def __init__(
        self,
        model: Model,
        base_url: str,
        *,
        clock: Clock | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(model, clock=clock)
        self._sdk = sdk("ollama")
        self.local = stays_here(base_url)
        self._client = self._sdk.AsyncClient(host=base_url, transport=transport)
        self.capabilities = ProviderCapabilities(
            tools=True,
            structured_output=True,
            json_mode=True,
            streaming=False,
            prompt_caching=False,
            reports_cost=False,
            max_context=model.price.context,
        )

    async def _ask(
        self,
        messages: list[Message],
        tools: list[ToolSchema],
        response_model: type[BaseModel] | None,
        options: CallOptions,
    ) -> Answer:
        pieces = await self._client.chat(
            model=self.model_id,
            messages=[{"role": m.role, "content": m.content} for m in messages],
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": inlined(t.input_schema),
                    },
                }
                for t in tools
            ],
            think=False,
            # Every field is required, or a small model leaves out the ones it may.
            format=strict(response_model) if response_model else None,
            options={
                "temperature": options.temperature,
                "num_predict": self._room(options),
                # The default is small, and what does not fit is cut off without a word.
                "num_ctx": self.price.context,
            },
            stream=True,
        )
        text: list[str] = []
        asked: list[Any] = []
        reply = None
        async for piece in each_within(pieces, self._limit(options)):
            text.append(piece.message.content or "")
            asked += piece.message.tool_calls or []
            reply = piece
        if reply is None or not reply.done:
            raise TransientError(f"{self.name}: the answer stopped in the middle")
        calls = [
            ToolCall(
                call_id=f"{options.step}-{options.call_index}-{i}",
                name=call.function.name,
                arguments=arguments_of(dict(call.function.arguments)),
            )
            for i, call in enumerate(asked)
        ]
        finish = reply.done_reason or "stop"
        return Answer(
            content="".join(text),
            tool_calls=calls,
            usage=Usage(
                input_tokens=reply.prompt_eval_count or 0, output_tokens=reply.eval_count or 0
            ),
            finish_reason="tool_calls" if calls and finish == "stop" else finish,
            model=reply.model or "",
        )

    def _understood(self, error: Exception) -> ForemanError:
        if isinstance(error, httpx.TimeoutException):
            return NoAnswer(f"{self.name}: timed out")
        if isinstance(error, self._sdk.ResponseError):
            if error.status_code == 404:
                return PermanentError(
                    f"{self.name}: {self.model_id} is not here. Get it with: "
                    f"ollama pull {self.model_id}"
                )
            if error.status_code < 400:
                # It had begun to answer, and then something broke.
                return TransientError(f"{self.name}: the answer stopped in the middle")
            return http_failure(self.name, error.status_code, detail=error.error)
        if isinstance(error, httpx.TransportError | ConnectionError):
            return TransientError(f"{self.name}: could not connect. Is it running?")
        return PermanentError(f"{self.name}: {type(error).__name__}")


class OllamaEmbedder:
    """Vectors from a local embedding model."""

    def __init__(
        self,
        model_id: str,
        base_url: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float = 120.0,
    ) -> None:
        self.model_id = model_id
        self._sdk = sdk("ollama")
        self._client = self._sdk.AsyncClient(
            host=base_url, transport=transport, timeout=timeout_seconds
        )

    async def embed(self, texts: list[str]) -> list[list[float]]:
        try:
            reply = await self._client.embed(model=self.model_id, input=texts)
        except self._sdk.ResponseError as exc:
            raise http_failure("ollama", exc.status_code, detail=exc.error) from exc
        except (httpx.TransportError, ConnectionError) as exc:
            raise TransientError("ollama: could not connect. Is it running?") from exc
        return [list(vector) for vector in reply.embeddings]
