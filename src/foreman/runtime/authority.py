"""The run's own check on a write: does it carry out what the rules decided?

RBAC asks whether this agent may write at all. This asks whether this write is the
one the run decided on. A fooled model can propose anything, and only the exact
order, line, quantity and price the rules approved get through.
"""

from __future__ import annotations

from foreman.agent.toolset import WriteCheck, WriteFacts
from foreman.core.errors import HumanRequired, ToolError
from foreman.governance.audit import AuditLog
from foreman.models.agent_state import AgentState
from foreman.rules.decision_tables import PolicyDocument
from foreman.rules.engine import LineFacts, decide
from foreman.rules.policies import current_policy
from foreman.security.guardrails.base import ActionRequest, Verdict, VerdictKind

__all__ = ["DecisionGuard", "policy_in_force", "policy_write_check", "rule_descriptions"]

#: What the last check before a write can know from the order alone.
_WRITE_TABLES = frozenset({"price", "quantity", "spend", "preconditions"})


def policy_in_force(audit: AuditLog | None = None) -> PolicyDocument:
    """The rules this system runs under. With a log, a change of version is put on record."""
    policy = current_policy()
    if audit is None:
        return policy
    before = audit.find(action="policy:version")
    now = f"v{policy.version}"
    if not before or before[-1].rule_version != now:
        audit.record(
            tenant_id="*",
            principal="system",
            action="policy:version",
            decision="in_force",
            reason=f"was {before[-1].rule_version}" if before else "first use",
            rule_version=now,
        )
    return policy


def rule_descriptions() -> dict[str, str]:
    """Every rule in force and what it is for."""
    return {r.rule_id: r.description for table in current_policy().tables for r in table.rules}


def policy_write_check(policy: PolicyDocument) -> WriteCheck:
    """The policy, asked once more at the moment of writing.

    It runs inside the write tool, so it covers callers that never had a run, such
    as another agent on the MCP server.
    """

    def check(facts: WriteFacts) -> None:
        terms = facts.terms
        decision = decide(
            LineFacts(
                price_variance=(terms.unit_price - facts.ordered_price) / facts.ordered_price,
                line_value=terms.value,
                confirmed_quantity=terms.quantity,
                ordered_quantity=facts.ordered_quantity,
                order_open=facts.order_open,
            ),
            policy,
            only=_WRITE_TABLES,
        )
        if not decision.outcome.permits_write:
            raise HumanRequired(decision.explanation, rule=decision.primary.rule_id)

    return check


class DecisionGuard:
    name = "run_decision"

    def __init__(self, state: AgentState) -> None:
        self._state = state

    def _verdict(self, kind: VerdictKind, rule: str, reason: str) -> Verdict:
        return Verdict(kind=kind, guardrail=self.name, rule=rule, reason=reason)

    async def check(self, request: ActionRequest) -> Verdict:
        terms = request.terms
        if terms is None:
            return self._verdict(VerdictKind.ALLOW, "", "")
        if terms.po_number != self._state.po_number:
            return self._verdict(
                VerdictKind.BLOCK, "OTHER_ORDER", "this run may only write to its own order"
            )
        line = self._state.line_states.get(terms.line_id)
        if line is None:
            return self._verdict(
                VerdictKind.HUMAN, "UNKNOWN_LINE", f"{terms.line_id} is not a line of this order"
            )
        if request.approval is not None:
            return self._verdict(VerdictKind.ALLOW, "", "")
        if line.status.is_terminal:
            raise ToolError(
                f"line {line.line_id} is already {line.status}",
                error_type="precondition",
                suggestion="Leave it alone and handle the lines that are PENDING.",
            )
        if line.outcome is None or not line.outcome.permits_write:
            return self._verdict(VerdictKind.HUMAN, "DECISION_FORBIDS", line.explanation)
        if (terms.quantity, terms.unit_price) != (line.confirmed_quantity, line.confirmed_price):
            return self._verdict(
                VerdictKind.HUMAN,
                "TERMS_DIFFER",
                "the quantity or price is not what the supplier confirmed",
            )
        return self._verdict(VerdictKind.ALLOW, "", "")
