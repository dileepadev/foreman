"""The error taxonomy the whole system classifies against.

Failures are classified before they are handled. The distinction that matters
most is between :class:`ToolError` and :class:`PolicyViolation`: a tool error is
a conversation with the model, and a policy violation is not negotiable.

See ``docs/architecture.md`` section 7.
"""

from __future__ import annotations

from typing import Literal

__all__ = [
    "AuthExpired",
    "BudgetExceeded",
    "CircuitOpen",
    "ConflictError",
    "ForemanError",
    "HumanRequired",
    "NotFound",
    "Paused",
    "PermanentError",
    "PolicyViolation",
    "ToolError",
    "TransientError",
]


class ForemanError(Exception):
    """Base class for every error this system raises on purpose."""


class TransientError(ForemanError):
    """A failure that may succeed if tried again.

    Connection resets, timeouts, 429s and 5xx responses. Retried with backoff
    and jitter, honouring ``Retry-After`` when the server sends one.
    """

    def __init__(
        self,
        message: str,
        *,
        retry_after_seconds: float | None = None,
        unanswered: bool = False,
    ) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds
        #: The request left and no answer came back, so it may have been carried out.
        self.unanswered = unanswered


class RateLimited(TransientError):  # noqa: N818
    """The system is up, and asked to be called less often.

    Retried like any other transient failure. It is not an outage, so it does not open a
    connector's breaker: giving up on a busy system fails work that only had to wait.
    """


class CircuitOpen(TransientError):  # noqa: N818
    """The breaker is open, so the call was not made.

    It may work later, but not within this operation, so it is never retried in place.
    """


class OutcomeUnknown(ForemanError):  # noqa: N818
    """A write was sent and nobody knows whether it was made.

    Neither a success nor a failure, and reporting it as either would be a silent error.
    Only the system it was sent to can say, so it has to be asked.
    """


class PermanentError(ForemanError):
    """A failure that will not succeed if tried again.

    A malformed payload, a missing record, a scope the caller does not hold.
    Retrying wastes budget and hides the real fault behind a slow failure.
    """


class NotFound(PermanentError):  # noqa: N818
    """There is no such record, or none this caller may know about. The two look alike."""


class AuthExpired(ForemanError):  # noqa: N818
    """A credential was refused. Refresh it once, then give up.

    Neither transient nor permanent: the same request with a new token may work,
    and the same request with the same token never will.
    """


class ConflictError(ForemanError):
    """Someone else changed the record first.

    Handled by reading again and deciding again. Never by writing harder.
    """


class ToolError(ForemanError):
    """A tool ran and failed in a way the model can correct.

    This is feedback, not a stack trace. ``suggestion`` is the part that makes
    the next attempt better, so it is required rather than optional.
    """

    def __init__(
        self,
        message: str,
        *,
        error_type: Literal["validation", "precondition", "not_found", "conflict"],
        suggestion: str,
    ) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.suggestion = suggestion

    def as_model_feedback(self) -> str:
        """Render for the model. Never includes internals or a traceback."""
        return f"{self.error_type}: {self} — {self.suggestion}"


# N818: the "Error" suffix is skipped on the next two deliberately. These names
# are documented vocabulary across AGENTS.md, FOREMAN_SPEC.md and architecture.md,
# and the ToolError / PolicyViolation pairing is the point being made.
class PolicyViolation(ForemanError):  # noqa: N818
    """An action was refused by policy.

    Never phrased as advice and never returned to the model as something to fix.
    A model told "you lack the write:orders scope" will try to acquire it.
    """

    def __init__(
        self,
        message: str,
        *,
        rule: str,
        principal: str | None = None,
    ) -> None:
        super().__init__(message)
        self.rule = rule
        self.principal = principal


class HumanRequired(ForemanError):  # noqa: N818
    """The action is reasonable and is not this system's to take.

    Not a refusal and not a mistake. The work is prepared and a person decides.
    """

    def __init__(self, message: str, *, rule: str) -> None:
        super().__init__(message)
        self.rule = rule


class BudgetExceeded(ForemanError):  # noqa: N818
    """A spending ceiling would be breached.

    Raised *before* the call is made. A budget discovered after the spend is a
    report, not a control.
    """

    def __init__(
        self,
        message: str,
        *,
        limit_cents: int,
        spent_cents: int,
        scope: Literal["run", "tenant_daily", "global_daily"],
    ) -> None:
        super().__init__(message)
        self.limit_cents = limit_cents
        self.spent_cents = spent_cents
        self.scope = scope


class Paused(ForemanError):  # noqa: N818
    """An operator has switched this work off. Nothing was started and nothing is lost."""
