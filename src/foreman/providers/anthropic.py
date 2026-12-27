"""Claude, over the Messages API.

The native API and not the compatible one, for what it alone offers: control over the
prompt cache, and a count of what that cache read and wrote.

Two of its features are left alone on purpose. The API can retry a refused request on
another model by itself, and Foreman does not ask it to: a second model that answers
unseen is a change nobody can find in the trace, so the router's own chain does that job.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, SecretStr

from foreman.core.errors import ForemanError, PermanentError, TransientError
from foreman.models.agent_state import ToolCall
from foreman.providers.base import (
    CallOptions,
    Message,
    ProviderCapabilities,
    ToolSchema,
    Usage,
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

__all__ = ["AnthropicProvider"]

_FINISH = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "tool_use": "tool_calls",
    "max_tokens": "length",
    "model_context_window_exceeded": "length",
}


class AnthropicProvider(Adapter):
    name = "anthropic"

    def __init__(
        self, model: Model, key: SecretStr, *, clock: Clock | None = None, http_client: Any = None
    ) -> None:
        super().__init__(model, clock=clock)
        self._sdk = sdk("anthropic")
        self._client = self._sdk.AsyncAnthropic(
            api_key=key.get_secret_value(), max_retries=0, http_client=http_client
        )
        self.capabilities = ProviderCapabilities(
            tools=True,
            structured_output=True,
            json_mode=False,
            streaming=False,
            prompt_caching=True,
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
        request: dict[str, Any] = {
            "model": self.model_id,
            "max_tokens": self._room(options),
            "messages": [
                # An empty turn is refused, and an earlier answer may have been empty.
                {"role": m.role, "content": m.content or "(no answer)"}
                for m in messages
                if m.role != "system"
            ],
        }
        system = [_block(m) for m in messages if m.role == "system"]
        if system:
            request["system"] = system
        if tools:
            # Tools are cached with the system prompt, because they come before it.
            request["tools"] = [
                {"name": t.name, "description": t.description, "input_schema": t.input_schema}
                for t in tools
            ]
        output: dict[str, Any] = {}
        if self.price.effort:
            output["effort"] = self.price.effort
        if response_model:
            schema = self._sdk.transform_schema(strict(response_model))
            output["format"] = {"type": "json_schema", "schema": schema}
        if output:
            request["output_config"] = output
        reply = await self._client.messages.create(**request)

        usage = _usage(reply.usage)
        reason = str(reply.stop_reason)
        if reason == "refusal":
            raise ModelRefused(f"{self.name}: {self.model_id} declined to answer", usage)
        said = [block.text for block in reply.content if block.type == "text"]
        if reason == "schema_enforcement_failed":
            said = []  # Not the shape that was asked for, so there is nothing to read.
        return Answer(
            # Anything before the last block is talk on the way to the answer.
            content=(said[-1] if said else "") if response_model else "".join(said),
            tool_calls=[
                ToolCall(call_id=block.id, name=block.name, arguments=arguments_of(block.input))
                for block in reply.content
                if block.type == "tool_use"
            ],
            usage=usage,
            finish_reason=_FINISH.get(reason, reason),
            model=reply.model,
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


def _block(message: Message) -> dict[str, Any]:
    block: dict[str, Any] = {"type": "text", "text": message.content}
    if message.cache_boundary:
        block["cache_control"] = {"type": "ephemeral"}
    return block


def _usage(found: Any) -> Usage:
    """``input_tokens`` is only what the cache did not cover. The prompt is all three."""
    read = found.cache_read_input_tokens or 0
    written = found.cache_creation_input_tokens or 0
    return Usage(
        input_tokens=found.input_tokens + read + written,
        output_tokens=found.output_tokens,
        cached_tokens=read,
        cache_write_tokens=written,
    )
