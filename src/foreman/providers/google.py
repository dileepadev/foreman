"""Gemini, over its own API."""

from __future__ import annotations

from typing import Any

import httpx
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
from foreman.providers.schema import inlined, strict
from foreman.providers.vendor import (
    Adapter,
    Answer,
    Model,
    ModelRefused,
    NoAnswer,
    arguments_of,
    http_failure,
    sdk,
    system_text,
)
from foreman.utils.clock import Clock

__all__ = ["GoogleProvider"]

_REFUSED = frozenset({"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII"})
_FINISH = {"STOP": "stop", "MAX_TOKENS": "length"}


class GoogleProvider(Adapter):
    name = "google"

    def __init__(
        self,
        model: Model,
        key: SecretStr,
        *,
        clock: Clock | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(model, clock=clock)
        self._types = sdk("google.genai.types")
        self._errors = sdk("google.genai.errors")
        self._client = sdk("google.genai").Client(
            api_key=key.get_secret_value(),
            # Said outright, or a variable in the environment could send this elsewhere.
            vertexai=False,
            http_options=self._types.HttpOptions(httpx_async_client=http_client),
        )
        self.capabilities = ProviderCapabilities(
            tools=True,
            structured_output=True,
            json_mode=True,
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
        config: dict[str, Any] = {
            "system_instruction": system_text(messages) or None,
            "max_output_tokens": self._room(options),
            # The SDK can run tools by itself. Here a call is a proposal, never an action.
            "automatic_function_calling": {"disable": True},
        }
        if self.price.effort:
            config["thinking_config"] = {"thinking_level": self.price.effort.upper()}
        if self.price.temperature:
            config["temperature"] = options.temperature
        if tools:
            config["tools"] = [
                {
                    "function_declarations": [
                        {
                            "name": t.name,
                            "description": t.description,
                            "parameters_json_schema": inlined(t.input_schema),
                        }
                        for t in tools
                    ]
                }
            ]
        if response_model:
            config["response_mime_type"] = "application/json"
            config["response_json_schema"] = strict(response_model)
        reply = await self._client.aio.models.generate_content(
            model=self.model_id,
            contents=[
                {
                    "role": "model" if m.role == "assistant" else "user",
                    "parts": [{"text": m.content or "(no answer)"}],
                }
                for m in messages
                if m.role != "system"
            ],
            config=self._types.GenerateContentConfig(**config),
        )

        usage = _usage(reply.usage_metadata)
        candidate = reply.candidates[0] if reply.candidates else None
        reason = candidate.finish_reason.value if candidate and candidate.finish_reason else ""
        if candidate is None or reason in _REFUSED:
            raise ModelRefused(f"{self.name}: {self.model_id} declined to answer", usage)
        parts = (candidate.content.parts if candidate.content else None) or []
        calls = [
            ToolCall(
                call_id=part.function_call.id or f"{options.step}-{options.call_index}-{i}",
                name=part.function_call.name or "",
                arguments=arguments_of(part.function_call.args),
            )
            for i, part in enumerate(parts)
            if part.function_call
        ]
        finish = _FINISH.get(reason, reason.lower())
        return Answer(
            content="".join(part.text for part in parts if part.text and not part.thought),
            tool_calls=calls,
            usage=usage,
            finish_reason="tool_calls" if calls and finish == "stop" else finish,
            model=reply.model_version or "",
        )

    def _understood(self, error: Exception) -> ForemanError:
        if isinstance(error, httpx.TimeoutException):
            return NoAnswer(f"{self.name}: timed out")
        if isinstance(error, self._errors.APIError):
            headers = getattr(error.response, "headers", None)
            return http_failure(
                self.name, error.code, headers=headers, detail=str(error.message or "")
            )
        if isinstance(error, httpx.TransportError):
            return TransientError(f"{self.name}: could not connect")
        return PermanentError(f"{self.name}: {type(error).__name__}")


def _usage(found: Any) -> Usage:
    if found is None:
        return Usage()
    return Usage(
        input_tokens=found.prompt_token_count or 0,
        # Thinking is billed as output, and counted apart from it.
        output_tokens=(found.candidates_token_count or 0) + (found.thoughts_token_count or 0),
        cached_tokens=found.cached_content_token_count or 0,
    )
