"""Answers worth not paying for twice.

Two caches in one table. The exact one is safe for anything: the same words, to the same
model, for the same tenant. The semantic one matches questions that mean the same, and two
questions that look the same to an embedding can have different right answers. So it is
off unless asked for, it only ever serves explanations, and a hit says that it was one.

See ``docs/models.md`` section 7.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta
from decimal import Decimal

from pydantic import BaseModel, ConfigDict

from foreman.core.jsonsafe import canonical_dumps
from foreman.providers.base import (
    CallOptions,
    EmbeddingProvider,
    Message,
    ProviderResponse,
    StepKind,
    ToolSchema,
    Usage,
)
from foreman.utils.clock import Clock, SystemClock
from foreman.utils.sqlite import Database

__all__ = ["Request", "ResponseCache"]

#: Close to identical. Below this, a different question could borrow the answer.
ALIKE = 0.97

_SCHEMA = """
CREATE TABLE IF NOT EXISTS model_cache (
    key TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, around TEXT NOT NULL,
    question TEXT NOT NULL, vector TEXT NOT NULL, body TEXT NOT NULL, expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS model_cache_around ON model_cache (tenant_id, around);
"""


class Request(BaseModel):
    """What a cached answer was an answer to."""

    model_config = ConfigDict(frozen=True)

    tenant_id: str
    #: Everything that could change the answer.
    key: str
    #: The same, without the question. Alike questions are compared inside this.
    around: str
    #: Empty unless an answer to a similar question would do.
    question: str = ""

    @classmethod
    def of(
        cls,
        model: str,
        messages: list[Message],
        tools: list[ToolSchema],
        response_model: type[BaseModel] | None,
        options: CallOptions,
    ) -> Request:
        def digest(said: list[str]) -> str:
            whole = {
                "tenant": options.tenant_id,
                "model": model,
                "step": options.step,
                "roles": [m.role for m in messages],
                "said": said,
                "tools": [t.model_dump() for t in tools],
                "shape": response_model.model_json_schema() if response_model else None,
                "temperature": options.temperature,
                "limit": options.max_output_tokens,
            }
            return hashlib.sha256(canonical_dumps(whole).encode()).hexdigest()

        said = [m.content for m in messages]
        question = "" if options.feeds_write or options.sensitive else options.question
        return cls(
            tenant_id=options.tenant_id,
            key=digest(said),
            around=digest([text.replace(question, "\0") if question else text for text in said]),
            question=question,
        )


class ResponseCache:
    name = "model_cache"

    def __init__(
        self,
        db: Database,
        *,
        ttl_seconds: int = 3600,
        embedder: EmbeddingProvider | None = None,
        clock: Clock | None = None,
    ) -> None:
        """Pass an ``embedder`` to switch semantic matching on."""
        self._db = db
        self._db.script(_SCHEMA)
        self._ttl = timedelta(seconds=ttl_seconds)
        self._embedder = embedder
        self._clock = clock or SystemClock()

    @staticmethod
    def applies(options: CallOptions) -> bool:
        # A canary asks whether the model has changed. An old answer would always say no.
        return options.step is not StepKind.CANARY

    async def get(self, request: Request) -> ProviderResponse | None:
        now = self._clock.now().isoformat()
        rows = await self._db.aquery(
            "SELECT body FROM model_cache WHERE key = ? AND tenant_id = ? AND expires_at > ?",
            (request.key, request.tenant_id, now),
        )
        if rows:
            return _served(rows[0][0], "exact")
        if self._embedder is None or not request.question:
            return None
        rows = await self._db.aquery(
            "SELECT question, vector, body FROM model_cache"
            " WHERE tenant_id = ? AND around = ? AND question != '' AND expires_at > ?",
            (request.tenant_id, request.around, now),
        )
        if not rows:
            return None
        asked = (await self._embedder.embed([request.question]))[0]
        likeness, body = max(
            (
                (sum(a * b for a, b in zip(asked, json.loads(vector), strict=True)), body)
                for question, vector, body in rows
                if _figures(question) == _figures(request.question)
            ),
            default=(0.0, ""),
        )
        return _served(body, "semantic") if likeness >= ALIKE else None

    async def put(self, request: Request, response: ProviderResponse) -> None:
        now = self._clock.now()
        vector: list[float] = []
        if self._embedder is not None and request.question:
            vector = (await self._embedder.embed([request.question]))[0]
        row = (
            request.key,
            request.tenant_id,
            request.around,
            request.question if vector else "",
            json.dumps(vector),
            response.model_dump_json(),
            (now + self._ttl).isoformat(),
        )
        await self._db.aexecute("DELETE FROM model_cache WHERE expires_at <= ?", (now.isoformat(),))
        await self._db.aexecute(
            "INSERT OR REPLACE INTO model_cache VALUES (?, ?, ?, ?, ?, ?, ?)", row
        )

    # --- Forgetting -----------------------------------------------------------
    # Of a question only its hash is kept, unless it is there to be compared.

    async def erase_entity(self, tenant_id: str, entity_id: str) -> int:
        return await self._db.aexecute(
            "DELETE FROM model_cache WHERE tenant_id = ? AND mentions(question || ' ' || body, ?)",
            (tenant_id, entity_id),
        )

    async def mentions_entity(self, tenant_id: str, entity_id: str) -> bool:
        found = await self._db.aquery(
            "SELECT 1 FROM model_cache WHERE tenant_id = ?"
            " AND mentions(question || ' ' || body, ?) LIMIT 1",
            (tenant_id, entity_id),
        )
        return bool(found)

    async def expire(self, tenant_id: str, before: datetime) -> int:
        return await self._db.aexecute(
            "DELETE FROM model_cache WHERE tenant_id = ? AND expires_at <= ?",
            (tenant_id, before.isoformat()),
        )


def _figures(text: str) -> set[str]:
    """Part numbers, amounts and dates. One character apart is a different question."""
    return set(re.findall(r"[\w.\-]*\d[\w.\-]*", text.casefold()))


def _served(body: str, how: str) -> ProviderResponse:
    """The answer again, for nothing. What it cost was counted when it was first given."""
    return ProviderResponse.model_validate_json(body).model_copy(
        update={"cache_hit": how, "cost_cents": Decimal(0), "latency_ms": 0, "usage": Usage()}
    )
