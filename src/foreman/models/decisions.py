"""The vocabulary shared by the rules engine and everything that reads a decision."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict

from foreman.core.types import Money

__all__ = ["FollowUp", "Outcome", "RuleRef", "SourceConflict", "Variance"]


class Outcome(StrEnum):
    """What a rule says should happen, ordered from least to most cautious."""

    AUTO_CONFIRM = "AUTO_CONFIRM"
    AUTO_CONFIRM_FLAGGED = "AUTO_CONFIRM_FLAGGED"
    PARTIAL_CONFIRM = "PARTIAL_CONFIRM"
    ESCALATE_BUYER = "ESCALATE_BUYER"
    ESCALATE_MANAGER = "ESCALATE_MANAGER"
    BLOCK = "BLOCK"

    @property
    def severity(self) -> int:
        return list(Outcome).index(self)

    @property
    def permits_write(self) -> bool:
        return self.severity <= Outcome.PARTIAL_CONFIRM.severity

    @property
    def needs_human(self) -> bool:
        return self in (Outcome.ESCALATE_BUYER, Outcome.ESCALATE_MANAGER)


class RuleRef(BaseModel):
    """A rule that fired, with enough detail to explain the decision later."""

    model_config = ConfigDict(frozen=True)

    rule_id: str
    version: int
    table: str
    outcome: Outcome
    owner: str
    description: str
    observed: str
    policy_version: int

    @property
    def label(self) -> str:
        return f"{self.rule_id} v{self.version}"


class FollowUp(BaseModel):
    """Work a confirmation leaves behind, such as chasing the rest of a short line."""

    model_config = ConfigDict(frozen=True)

    kind: str
    detail: str


class Variance(BaseModel):
    """The difference between what was ordered and what was confirmed on one line."""

    model_config = ConfigDict(frozen=True)

    line_id: str
    price_variance: Money
    quantity_delta: int
    slip_days: int | None


class SourceConflict(BaseModel):
    """Two systems disagree about one field. A value, not a log line."""

    model_config = ConfigDict(frozen=True)

    field: str
    entity: str
    authority: str
    authority_value: str
    other: str
    other_value: str
