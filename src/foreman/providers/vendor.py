"""What every adapter over a real model has in common.

An adapter translates one request and one answer. Timing, pricing and the meaning of an
error are the same whoever is asked, so they are here. Retries are not: a retry is money,
so the router decides on it, with the budget in view.
"""

from __future__ import annotations

import asyncio
import importlib
from abc import abstractmethod
from collections.abc import Mapping
from decimal import Decimal
from types import ModuleType
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from foreman.core.errors import ForemanError, PermanentError, TransientError
from foreman.core.jsonsafe import decimalise, loads
from foreman.models.agent_state import ToolCall
from foreman.providers.base import (
    CallOptions,
    LLMProvider,
    Message,
    ModelTier,
    ProviderCapabilities,
    ProviderResponse,
    ToolSchema,
    Usage,
)
from foreman.providers.cost import Price
from foreman.utils.clock import Clock, SystemClock
from foreman.utils.retry import classify_http_error

__all__ = [
    "Answer",
    "Model",
    "ModelRefused",
    "NoAnswer",
    "Vendor",
    "arguments_of",
    "http_failure",
    "sdk",
    "system_text",
]


class NoAnswer(TransientError):  # noqa: N818
    """Nothing came back in time. The vendor may have worked on it, and may charge for it."""


class ModelRefused(PermanentError):  # noqa: N818
    """The model answered that it will not answer. That was paid for."""

    def __init__(self, message: str, usage: Usage) -> None:
        super().__init__(message)
        self.usage = usage


class Answer(BaseModel):
    """What an adapter makes of one reply."""

    content: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    usage: Usage = Field(default_factory=Usage)
    #: ``stop``, ``tool_calls``, ``length``, or the vendor's own word for anything else.
    finish_reason: str = "stop"
    #: The exact model that answered. A name that moves is not a record of anything.
    model: str = ""


class Model(BaseModel):
    """Which model to call, in which role, and what is known about it."""

    model_config = ConfigDict(frozen=True)

    model_id: str
    tier: ModelTier
    price: Price


class Vendor(LLMProvider, Protocol):
    """An :class:`LLMProvider` that the router can price and place."""

    @property
    def price(self) -> Price: ...
    @property
    def local(self) -> bool:
        """Whether what it is shown stays on this machine."""
        ...


class Adapter:
    """Implements everything in :class:`Vendor` except the conversation itself."""

    name: str
    capabilities: ProviderCapabilities
    local = False
    #: How much longer than asked this one is waited for.
    patience = 1.0
    #: Whether that limit is for each silence, which the adapter then keeps itself, and not
    #: for the whole answer.
    piecemeal = False

    def __init__(self, model: Model, *, clock: Clock | None = None) -> None:
        self.model_id = model.model_id
        self.tier = model.tier
        self.price = model.price
        self._clock = clock or SystemClock()

    async def complete(
        self,
        messages: list[Message],
        *,
        tools: list[ToolSchema] | None = None,
        response_model: type[BaseModel] | None = None,
        options: CallOptions,
    ) -> ProviderResponse:
        started = self._clock.monotonic()
        limit = self._limit(options)
        try:
            async with asyncio.timeout(None if self.piecemeal else limit):
                answer = await self._ask(messages, tools or [], response_model, options)
        except TimeoutError as exc:
            raise NoAnswer(f"{self.name}: no answer in {limit:g}s") from exc
        except ForemanError:
            raise
        except Exception as exc:
            raise self._understood(exc) from exc
        # Half a tool call is not a smaller tool call, so only a finished answer keeps them.
        calls = answer.tool_calls if answer.finish_reason == "tool_calls" else []
        return ProviderResponse(
            content=answer.content,
            tool_calls=calls,
            usage=answer.usage,
            provider=self.name,
            model=answer.model or self.model_id,
            tier=self.tier,
            latency_ms=round((self._clock.monotonic() - started) * 1000),
            finish_reason=answer.finish_reason,
            cost_cents=Decimal(0) if self.price.free else self.price.cost(answer.usage),
        )

    @abstractmethod
    async def _ask(
        self,
        messages: list[Message],
        tools: list[ToolSchema],
        response_model: type[BaseModel] | None,
        options: CallOptions,
    ) -> Answer: ...

    @abstractmethod
    def _understood(self, error: Exception) -> ForemanError:
        """The vendor's error, as one of ours."""

    def _limit(self, options: CallOptions) -> float:
        return options.timeout_seconds * self.patience

    def _room(self, options: CallOptions) -> int:
        """Output tokens to allow. Thinking is output, so it gets room of its own."""
        return options.max_output_tokens + self.price.thinking_room


def sdk(name: str) -> ModuleType:
    """A vendor's package, asked for only when that vendor is used."""
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        raise PermanentError(
            f"{name} is not installed. Install it with: uv sync --group models"
        ) from exc


def http_failure(
    provider: str, status: int, *, headers: Mapping[str, str] | None = None, detail: str = ""
) -> ForemanError:
    # A vendor quotes the key it was given when it refuses it, so that message is dropped.
    shown = "" if status in (401, 403) else " ".join(detail.split())[:300]
    return classify_http_error(
        status, headers=headers, detail=f"{provider}{f': {shown}' if shown else ''}"
    )


def system_text(messages: list[Message]) -> str:
    return "\n\n".join(m.content for m in messages if m.role == "system")


def arguments_of(raw: Any) -> dict[str, Any]:
    """Tool arguments as a dictionary, with no binary floats.

    Anything else becomes an empty one. Dispatch then says which arguments are missing,
    which is an answer the model can act on.
    """
    if isinstance(raw, str):
        try:
            raw = loads(raw or "{}")
        except ValueError:
            return {}
    found = decimalise(raw)
    return found if isinstance(found, dict) else {}
