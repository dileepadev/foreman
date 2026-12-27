"""Everyone who speaks ``POST /v1/chat/completions``: OpenAI, Groq and OpenRouter.

One adapter, and a short list of the ways they differ.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, SecretStr

from foreman.core.errors import ForemanError, PermanentError, TransientError
from foreman.models.agent_state import ToolCall
from foreman.providers.base import (
    CallOptions,
    Message,
    ModelTier,
    ProviderCapabilities,
    ToolSchema,
    Usage,
    estimate_tokens,
)
from foreman.providers.schema import strict
from foreman.providers.vendor import (
    Adapter,
    Answer,
    Model,
    ModelRefused,
    NoAnswer,
    arguments_of,
    http_failure,
    sdk,
)
from foreman.utils.clock import Clock

__all__ = ["DIALECTS", "Dialect", "OpenAICompatible"]


class Dialect(BaseModel):
    model_config = ConfigDict(frozen=True)

    base_url: str
    #: What the vendor calls the limit on output.
    limit: Literal["max_completion_tokens", "max_tokens"] = "max_completion_tokens"
    #: Says itself what a call cost, and takes a limit on the price with the request.
    broker: bool = False
    prompt_caching: bool = False


DIALECTS: Mapping[str, Dialect] = MappingProxyType(
    {
        "openai": Dialect(base_url="https://api.openai.com/v1", prompt_caching=True),
        "groq": Dialect(base_url="https://api.groq.com/openai/v1"),
        "openrouter": Dialect(
            base_url="https://openrouter.ai/api/v1", limit="max_tokens", broker=True
        ),
    }
)


class OpenAICompatible(Adapter):
    def __init__(
        self,
        name: str,
        model: Model,
        key: SecretStr,
        *,
        clock: Clock | None = None,
        http_client: Any = None,
    ) -> None:
        super().__init__(model, clock=clock)
        self.name = name
        self._dialect = DIALECTS[name]
        self._sdk = sdk("openai")
        self._client = self._sdk.AsyncOpenAI(
            api_key=key.get_secret_value(),
            base_url=self._dialect.base_url,
            max_retries=0,
            http_client=http_client,
        )
        self.capabilities = ProviderCapabilities(
            tools=True,
            structured_output=True,
            json_mode=True,
            streaming=False,
            prompt_caching=self._dialect.prompt_caching,
            reports_cost=self._dialect.broker,
            max_context=model.price.context,
        )

    async def _ask(
        self,
        messages: list[Message],
        tools: list[ToolSchema],
        response_model: type[BaseModel] | None,
        options: CallOptions,
    ) -> Answer:
        request: dict[str, Any] = {
            "model": self.model_id,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            self._dialect.limit: self._room(options),
        }
        if self.price.effort:
            request["reasoning_effort"] = self.price.effort
        if self.price.temperature:
            request["temperature"] = options.temperature
        if tools:
            request["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.input_schema,
                    },
                }
                for t in tools
            ]
        if response_model:
            request["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": response_model.__name__.strip("_"),
                    "schema": strict(response_model),
                    "strict": True,
                },
            }
        if self._dialect.broker:
            request["extra_body"] = {"provider": self._terms()}
        reply = await self._client.chat.completions.create(**request)

        if not reply.choices:  # A broker can answer 200 with an error inside.
            raise TransientError(f"{self.name}: the reply held no answer")
        choice = reply.choices[0]
        content = choice.message.content or ""
        usage = self._usage(reply.usage, messages, content)
        if choice.message.refusal or choice.finish_reason == "content_filter":
            raise ModelRefused(f"{self.name}: {self.model_id} declined to answer", usage)
        calls = [
            ToolCall(
                call_id=call.id,
                name=call.function.name,
                arguments=arguments_of(call.function.arguments),
            )
            for call in choice.message.tool_calls or []
            if call.type == "function"
        ]
        finish = str(choice.finish_reason)
        return Answer(
            content=content,
            tool_calls=calls,
            usage=usage,
            finish_reason="tool_calls" if calls and finish == "stop" else finish,
            model=reply.model,
        )

    def _terms(self) -> dict[str, Any]:
        """What a broker may do with this call. The ceiling makes our estimate hold."""
        terms: dict[str, Any] = {
            # Numbers on the wire. No arithmetic is done with them.
            "max_price": {
                "prompt": float(self.price.input),
                "completion": float(self.price.output),
            },
            "require_parameters": True,
            "data_collection": "deny",
        }
        if self.tier is ModelTier.SMALL:
            terms["sort"] = "price"
        return terms

    def _usage(self, found: Any, messages: list[Message], content: str) -> Usage:
        if found is None:
            # Not told, so guessed high. A call that counts as nothing holds no limit.
            return Usage(
                input_tokens=sum(estimate_tokens(m.content) for m in messages),
                output_tokens=estimate_tokens(content) + self.price.thinking_room,
            )
        details = found.prompt_tokens_details
        cost = getattr(found, "cost", None) if self._dialect.broker else None
        return Usage(
            input_tokens=found.prompt_tokens,
            output_tokens=found.completion_tokens,
            cached_tokens=getattr(details, "cached_tokens", None) or 0,
            cache_write_tokens=getattr(details, "cache_write_tokens", None) or 0,
            reported_cost_cents=None if cost is None else Decimal(str(cost)) * 100,
        )

    def _understood(self, error: Exception) -> ForemanError:
        if isinstance(error, self._sdk.APITimeoutError):
            return NoAnswer(f"{self.name}: timed out")
        if isinstance(error, self._sdk.APIStatusError):
            return http_failure(
                self.name,
                error.status_code,
                headers=error.response.headers,
                detail=error.message,
            )
        if isinstance(error, self._sdk.APIConnectionError):
            return TransientError(f"{self.name}: could not connect")
        return PermanentError(f"{self.name}: {type(error).__name__}")
