"""What should have happened, according to somebody other than the agent."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict

__all__ = ["Label", "LabelSource"]


class LabelSource(StrEnum):
    GOLDEN = "golden"
    #: The person who decided an escalation, saying whether it needed them.
    REVIEW = "review"
    #: A sampled run, checked by someone who was not shown the agent's reasoning.
    AUDIT = "audit"
    SHADOW = "shadow"
    #: The ledger did not add up, weeks later.
    RECONCILIATION = "reconciliation"


class Label(BaseModel):
    model_config = ConfigDict(frozen=True)

    tenant_id: str
    run_id: str
    line_id: str
    source: LabelSource
    #: Whether a person should have decided this line.
    needs_human: bool
    #: Whether what was written was right. ``None`` when nothing was written.
    correct: bool | None = None
    by: str = ""
    note: str = ""
    at: datetime
