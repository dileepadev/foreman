"""One interface over every model, and an honest statement of what each can do.

Providers are not interchangeable. Send a tool call to a model without tools and
nothing fails: a fluent paragraph describes the call it would have made. So each
provider declares its capabilities, and the router reads them before dispatch.

See ``docs/models.md`` section 1.
"""

from __future__ import annotations

from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from foreman.core.types import Money
from foreman.models.agent_state import ToolCall

__all__ = [
    "CallOptions",
    "EmbeddingProvider",
    "LLMProvider",
    "Message",
    "ModelTier",
    "ProviderCapabilities",
    "ProviderResponse",
    "StepKind",
    "ToolSchema",
    "Usage",
    "estimate_tokens",
]


class ModelTier(StrEnum):
    MOCK = "MOCK"
    SMALL = "SMALL"
    LARGE = "LARGE"


class StepKind(StrEnum):
    """What a call is for. Routing, scripting and cost reports all key on it."""

    CLASSIFY = "classify"
    ROUTE = "route"
    EXTRACT = "extract"
    CRITIQUE = "critique"
    DECIDE = "decide"
    PLAN = "plan"
    CHECK = "check"
    TRIAGE = "triage"
    DRAFT = "draft"
    ANSWER = "answer"
    SUMMARISE = "summarise"
    JUDGE = "judge"
    CANARY = "canary"


class Message(BaseModel):
    """One turn of text.

    There is no turn for a tool call or its result. Every step is shown the state as it
    stands, not a transcript, so nothing depends on how a vendor wants history replayed.
    """

    role: Literal["system", "user", "assistant"]
    content: str = ""
    #: Marks the end of a prefix that stays the same between calls.
    cache_boundary: bool = False


class ToolSchema(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    description: str
    input_schema: dict[str, Any]


class ProviderCapabilities(BaseModel):
    model_config = ConfigDict(frozen=True)

    tools: bool
    structured_output: bool
    json_mode: bool
    streaming: bool
    prompt_caching: bool
    reports_cost: bool
    max_context: int = Field(gt=0)


class Usage(BaseModel):
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    #: Of the input, what the vendor read from its prompt cache, and what it wrote to it.
    cached_tokens: int = Field(default=0, ge=0)
    cache_write_tokens: int = Field(default=0, ge=0)
    #: Set only by a provider that reports its own spend.
    reported_cost_cents: Money | None = None

    @property
    def total(self) -> int:
        return self.input_tokens + self.output_tokens


class ProviderResponse(BaseModel):
    content: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    usage: Usage = Field(default_factory=Usage)
    provider: str
    model: str
    tier: ModelTier
    latency_ms: int = 0
    finish_reason: str = "stop"
    cost_cents: Money = Decimal(0)
    cache_hit: Literal["exact", "semantic"] | None = None
    #: Who should have answered, when somebody else had to.
    fallback_from: str | None = None
    #: Why this answer deserves less trust than the step called for.
    degraded: str | None = None


class CallOptions(BaseModel):
    """Per-call settings. ``step`` and ``call_index`` also tell the mock where it is."""

    model_config = ConfigDict(frozen=True)

    step: StepKind
    call_index: int = 0
    temperature: float = 0.0
    max_output_tokens: int = 1024
    prompt_version: str = ""
    timeout_seconds: float = 60.0
    #: Anything that leads to a write. Never served from the semantic cache.
    feeds_write: bool = True
    #: The step sees personal data, so policy keeps it on a local provider.
    sensitive: bool = False
    #: Whether the answer takes judgement. ``None`` leaves that to the kind of step.
    judgement: bool | None = None
    #: The most that rests on this answer. An expensive decision gets the better model.
    value_at_risk: Money = Decimal(0)
    #: How often this question already got an answer that did not validate.
    failed_validations: int = 0
    #: The part of the prompt that two callers may word differently. Only explanations
    #: have one, and only they can be answered from the semantic cache.
    question: str = ""
    #: Who pays, and what the caches and the audit trail are partitioned by.
    tenant_id: str = "default"
    run_id: str = ""


class LLMProvider(Protocol):
    @property
    def name(self) -> str: ...
    @property
    def model_id(self) -> str: ...
    @property
    def tier(self) -> ModelTier: ...
    @property
    def capabilities(self) -> ProviderCapabilities: ...

    async def complete(
        self,
        messages: list[Message],
        *,
        tools: list[ToolSchema] | None = None,
        response_model: type[BaseModel] | None = None,
        options: CallOptions,
    ) -> ProviderResponse: ...


class EmbeddingProvider(Protocol):
    @property
    def model_id(self) -> str: ...

    async def embed(self, texts: list[str]) -> list[list[float]]: ...


def estimate_tokens(text: str) -> int:
    """A deliberately high guess, for budgets that must hold before the call.

    English runs near four characters to a token, and tables and part numbers run
    denser, so three is used. Bytes are counted, because in many scripts one character is
    a whole token. Guessing high costs a slightly early refusal. Guessing low costs money.
    """
    return len(text.encode()) // 3 + 1
