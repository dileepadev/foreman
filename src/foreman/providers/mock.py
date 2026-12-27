"""A scripted model: deterministic, offline and free.

It is the reason a failing test always means the code changed and never means a
model had a different day. A script says what the model answers at each point,
including the wrong answers a real one might give.

The provider keeps no position of its own. The caller says which call this is, so
a run that resumes in a new process carries on at the right line of the script.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, Field

from foreman.core.errors import ForemanError
from foreman.core.jsonsafe import dumps
from foreman.models.agent_state import ToolCall
from foreman.providers.base import (
    CallOptions,
    Message,
    ModelTier,
    ProviderCapabilities,
    ProviderResponse,
    StepKind,
    ToolSchema,
    Usage,
    estimate_tokens,
)

__all__ = ["HashEmbedder", "MockProvider", "Script", "ScriptExhausted", "Turn"]


class ScriptExhausted(ForemanError):  # noqa: N818
    """The agent asked for something the script never expected. A test bug or a real one."""


class Turn(BaseModel):
    """One scripted answer: text, structured data, tool calls, or a failure."""

    content: str = ""
    data: dict[str, Any] | None = None
    calls: list[tuple[str, dict[str, Any]]] = Field(default_factory=list)
    raises: Callable[[], Exception] | None = Field(default=None, exclude=True)


Responder = Callable[[list[Message], list[ToolSchema], CallOptions], Turn]
Script = Mapping[StepKind, Sequence[Turn] | Responder]


class MockProvider:
    name = "mock"

    def __init__(
        self,
        script: Script | None = None,
        *,
        model_id: str = "mock-1",
        name: str = "mock",
        tier: ModelTier = ModelTier.MOCK,
        capabilities: ProviderCapabilities | None = None,
    ) -> None:
        self.name = name
        self.model_id = model_id
        self.tier = tier
        self.capabilities = capabilities or ProviderCapabilities(
            tools=True,
            structured_output=True,
            json_mode=True,
            streaming=False,
            prompt_caching=False,
            reports_cost=False,
            max_context=128_000,
        )
        self._script = dict(script or {})
        self.calls: list[tuple[StepKind, int]] = []

    def _turn(self, messages: list[Message], tools: list[ToolSchema], options: CallOptions) -> Turn:
        scripted = self._script.get(options.step)
        if scripted is None:
            raise ScriptExhausted(f"no script for step {options.step}")
        if callable(scripted):
            return scripted(messages, tools, options)
        if options.call_index >= len(scripted):
            raise ScriptExhausted(f"script for {options.step} has {len(scripted)} turns")
        return scripted[options.call_index]

    async def complete(
        self,
        messages: list[Message],
        *,
        tools: list[ToolSchema] | None = None,
        response_model: type[BaseModel] | None = None,
        options: CallOptions,
    ) -> ProviderResponse:
        self.calls.append((options.step, options.call_index))
        turn = self._turn(messages, tools or [], options)
        if turn.raises:
            raise turn.raises()
        content = dumps(turn.data) if turn.data is not None else turn.content
        calls = [
            ToolCall(
                call_id=f"{options.step}-{options.call_index}-{i}", name=name, arguments=arguments
            )
            for i, (name, arguments) in enumerate(turn.calls)
        ]
        prompt = "".join(m.content for m in messages) + "".join(
            dumps(t.input_schema) + t.description for t in tools or []
        )
        answer = content + "".join(dumps(c.arguments) for c in calls)
        return ProviderResponse(
            content=content,
            tool_calls=calls,
            usage=Usage(
                input_tokens=estimate_tokens(prompt), output_tokens=estimate_tokens(answer)
            ),
            provider=self.name,
            model=self.model_id,
            tier=self.tier,
            cost_cents=Decimal(0),
            finish_reason="tool_calls" if calls else "stop",
        )


class HashEmbedder:
    """Deterministic embeddings from character trigrams.

    Similar text gets similar vectors, which is all the search tests need. It also
    fails the way real embeddings fail: ``WDG-003-A`` and ``WDG-003-B`` share nearly
    every trigram, so dense search alone cannot tell them apart.
    """

    def __init__(self, dimensions: int = 256) -> None:
        self.dimensions = dimensions
        self.model_id = f"hash-trigram-{dimensions}"

    def _vector(self, text: str) -> list[float]:
        vector = [0.0] * self.dimensions
        for word in re.findall(r"\w+", text.casefold()):
            padded = f"#{word}#"
            for i in range(max(1, len(padded) - 2)):
                digest = hashlib.blake2b(padded[i : i + 3].encode(), digest_size=4).digest()
                vector[int.from_bytes(digest, "big") % self.dimensions] += 1.0
        norm = math.sqrt(sum(v * v for v in vector))
        return [v / norm for v in vector] if norm else vector

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._vector(text) for text in texts]
