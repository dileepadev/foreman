"""Typed answers from an untrusted model.

Ask, validate, and on failure say exactly what was wrong and ask again, twice at
most. After that it raises. A caller gets validated data or an exception, and
never a dictionary that might be fine.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from foreman.core.errors import PermanentError
from foreman.core.jsonsafe import dumps, loads
from foreman.providers.base import CallOptions, LLMProvider, Message, ProviderResponse

__all__ = ["InvalidModelOutput", "complete_structured", "parse_model", "with_schema"]

T = TypeVar("T", bound=BaseModel)

_FENCE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL)
_THINKING = re.compile(r"^\s*<think>.*?</think>\s*", re.DOTALL)


class InvalidModelOutput(PermanentError):  # noqa: N818
    """The model could not produce valid data within its attempts."""


def parse_model[T: BaseModel](text: str, model: type[T]) -> T:
    """Parse and validate. Fences and thinking tags are formatting, so they are removed."""
    text = _THINKING.sub("", text)
    fenced = _FENCE.match(text)
    payload: Any = loads(fenced.group(1) if fenced else text)
    return model.model_validate(payload)


def with_schema(messages: list[Message], response_model: type[BaseModel]) -> list[Message]:
    """The schema asked for in words, for a provider that cannot be held to one."""
    schema = dumps(response_model.model_json_schema())
    ask = f"Reply with one JSON object that matches this schema, and nothing else:\n{schema}"
    return [*messages, Message(role="user", content=ask)]


def _problem(error: Exception) -> str:
    if isinstance(error, ValidationError):
        items = error.errors(include_url=False, include_input=False)
        return "; ".join(f"{'.'.join(map(str, i['loc'])) or 'root'}: {i['msg']}" for i in items[:8])
    return "the reply was not valid JSON"


async def complete_structured[T: BaseModel](
    provider: LLMProvider,
    messages: list[Message],
    response_model: type[T],
    *,
    options: CallOptions,
    max_repairs: int = 2,
    on_response: Callable[[ProviderResponse], Awaitable[None] | None] | None = None,
) -> T:
    """One validated answer. ``on_response`` sees every attempt, so all of them are paid for."""
    prompt = list(messages)
    if not provider.capabilities.structured_output:
        prompt = with_schema(prompt, response_model)
    problem = ""
    for attempt in range(max_repairs + 1):
        response = await provider.complete(
            prompt,
            response_model=response_model,
            options=options.model_copy(
                update={"call_index": options.call_index + attempt, "failed_validations": attempt}
            ),
        )
        if on_response:
            pending = on_response(response)
            if pending is not None:
                await pending
        try:
            return parse_model(response.content, response_model)
        except (ValidationError, ValueError) as exc:
            problem = _problem(exc)
            prompt += [
                Message(role="assistant", content=response.content),
                Message(
                    role="user",
                    content=f"That did not validate: {problem}. Reply with corrected JSON only.",
                ),
            ]
    raise InvalidModelOutput(
        f"{provider.name} gave no valid {response_model.__name__} "
        f"after {max_repairs + 1} attempts: {problem}"
    )
