"""What a runtime is. Anything below this line is shared by all of them.

See ``docs/agent-architecture.md`` section 2.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any, Protocol

from pydantic import BaseModel, Field

from foreman.models.agent_state import (
    AgentState,
    HumanDecision,
    RunLimits,
    RunStatus,
    StopReason,
)
from foreman.models.tenancy import Principal

__all__ = ["RunEvent", "RunHandle", "RunRequest", "Runtime", "new_run_id"]


def new_run_id() -> str:
    return f"run_{uuid.uuid4().hex[:16]}"


class RunRequest(BaseModel):
    po_number: str = Field(min_length=1, max_length=64)
    confirmation_id: str = Field(min_length=1, max_length=64)
    #: Who the agent acts for.
    caller: Principal
    scenario: str | None = None
    limits: RunLimits = Field(default_factory=RunLimits)
    run_id: str = Field(default_factory=new_run_id, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


class RunHandle(BaseModel):
    run_id: str
    status: RunStatus
    stop_reason: StopReason | None = None
    detail: str = ""


class RunEvent(BaseModel):
    """Something that happened, numbered so a dropped connection can pick up again."""

    run_id: str
    seq: int
    type: str
    at: datetime
    data: dict[str, Any] = Field(default_factory=dict)

    @property
    def is_last(self) -> bool:
        """Nothing more will happen, or nothing will until a person decides."""
        return self.type in ("run.finished", "run.paused")


class Runtime(Protocol):
    """Runs until the work is done or a person is needed, and can pick it up again."""

    @property
    def name(self) -> str: ...

    async def open(self, request: RunRequest) -> RunHandle:
        """Create the run and stop there. ``recover`` carries it on.

        Splitting ``start`` in two is what lets a service answer at once and still never
        lose a run: it is on disk before the caller hears about it.
        """
        ...

    async def start(self, request: RunRequest) -> RunHandle:
        """``open`` and ``recover`` in one, for a caller that waits."""
        ...

    async def resume(self, run_id: str, decision: HumanDecision) -> RunHandle: ...

    async def recover(self, run_id: str) -> RunHandle:
        """Continue a run whose process stopped, from its last checkpoint."""
        ...

    async def cancel(self, run_id: str) -> RunHandle:
        """End a run that is still going, whether or not anything is driving it."""
        ...

    async def abandon(self, run_id: str, detail: str) -> RunHandle:
        """End a run that keeps failing, and hand what is open to a person."""
        ...

    def stream(self, run_id: str) -> AsyncIterator[RunEvent]: ...

    async def state(self, run_id: str) -> AgentState: ...
