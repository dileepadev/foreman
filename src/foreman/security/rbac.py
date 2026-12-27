"""Authorisation, enforced at dispatch.

The model choosing a tool is a proposal. This module decides whether it happens,
from the principal, the tool and the amount, and from nothing the model said.

See ``docs/security.md`` section 5.
"""

from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel, ConfigDict

from foreman.core.types import Money
from foreman.models.tenancy import Principal, Role, Scope
from foreman.security.guardrails.base import ActionRequest, Verdict, VerdictKind

__all__ = [
    "ROLES",
    "Authority",
    "RbacGuardrail",
    "agent_principal",
    "authorise",
    "authority_of",
    "combined_authority",
]

_READS = frozenset(s for s in Scope if not s.is_write)

ROLES: dict[str, Role] = {
    role.name: role
    for role in (
        Role(
            name="viewer",
            scopes=frozenset({Scope.READ_ORDERS, Scope.READ_SUPPLIERS}),
            max_write_value=Decimal(0),
        ),
        Role(
            name="clerk",
            scopes=frozenset(
                {
                    Scope.READ_ORDERS,
                    Scope.READ_SUPPLIERS,
                    Scope.READ_CONTRACTS,
                    Scope.WRITE_ORDERS,
                }
            ),
            max_write_value=Decimal(5_000),
        ),
        Role(
            name="buyer",
            scopes=_READS | {Scope.WRITE_ORDERS, Scope.WRITE_ESCALATIONS},
            max_write_value=Decimal(25_000),
        ),
        Role(
            name="manager",
            scopes=_READS | {Scope.WRITE_ORDERS, Scope.WRITE_ESCALATIONS},
            max_write_value=Decimal(100_000),
        ),
        Role(
            name="agent",
            scopes=_READS | {Scope.WRITE_ORDERS, Scope.WRITE_ESCALATIONS},
            max_write_value=Decimal(25_000),
            requires_human_above=Decimal(5_000),
        ),
        # Reads untrusted documents, so it holds nothing worth stealing.
        Role(name="extractor", scopes=frozenset(), max_write_value=Decimal(0)),
        # Checks figures against the systems of record. Reads, never writes.
        Role(name="verifier", scopes=_READS, max_write_value=Decimal(0)),
        # Prepares cases for people. Cannot touch an order.
        Role(
            name="escalator",
            scopes=_READS | {Scope.WRITE_ESCALATIONS},
            max_write_value=Decimal(0),
        ),
    )
}


class Authority(BaseModel):
    """What someone may actually do, once every limit has been applied."""

    model_config = ConfigDict(frozen=True)

    scopes: frozenset[Scope]
    max_write_value: Money
    requires_human_above: Money | None


def agent_principal(tenant_id: str) -> Principal:
    """The agent's own identity in a tenant. It is never the person who called it."""
    return Principal(
        principal_id="agent:order-confirmation", tenant_id=tenant_id, role="agent", kind="agent"
    )


def authority_of(principal: Principal) -> Authority:
    """An unknown role has no authority. It is not an error a caller can learn from."""
    role = ROLES.get(principal.role)
    if role is None:
        return Authority(scopes=frozenset(), max_write_value=Decimal(0), requires_human_above=None)
    scopes = role.scopes
    if principal.granted_scopes is not None:
        scopes = scopes & principal.granted_scopes
    return Authority(
        scopes=scopes,
        max_write_value=role.max_write_value,
        requires_human_above=role.requires_human_above,
    )


def combined_authority(agent: Principal, caller: Principal) -> Authority:
    """The intersection. An agent never exceeds its own role, nor its caller's."""
    a, c = authority_of(agent), authority_of(caller)
    bands = [b for b in (a.requires_human_above, c.requires_human_above) if b is not None]
    return Authority(
        scopes=a.scopes & c.scopes,
        max_write_value=min(a.max_write_value, c.max_write_value),
        requires_human_above=min(bands) if bands else None,
    )


def authorise(request: ActionRequest) -> Verdict:
    """The decision. Pure, so every role, tool and value can be tested."""

    def verdict(kind: VerdictKind, rule: str, reason: str) -> Verdict:
        return Verdict(kind=kind, guardrail="rbac", rule=rule, reason=reason)

    if request.principal.tenant_id != request.caller.tenant_id:
        return verdict(VerdictKind.BLOCK, "TENANT_MISMATCH", "agent and caller tenants differ")

    authority = combined_authority(request.principal, request.caller)
    if request.required_scope not in authority.scopes:
        return verdict(VerdictKind.BLOCK, "SCOPE_MISSING", f"needs {request.required_scope}")
    if not request.mutates:
        return verdict(VerdictKind.ALLOW, "READ_ALLOWED", "")

    approval = request.approval
    ceiling = authority.max_write_value
    if request.tool_max_value is not None:
        ceiling = min(ceiling, request.tool_max_value)
    if approval is not None:
        reviewer = authority_of(approval.reviewer)
        if approval.reviewer.kind != "user":
            return verdict(VerdictKind.BLOCK, "APPROVER_NOT_HUMAN", "only a person may approve")
        if approval.reviewer.tenant_id != request.principal.tenant_id:
            return verdict(VerdictKind.BLOCK, "TENANT_MISMATCH", "reviewer is in another tenant")
        if request.required_scope not in reviewer.scopes:
            return verdict(VerdictKind.BLOCK, "SCOPE_MISSING", "the reviewer may not approve this")
        # Approval lifts the soft band. It never lifts the hard ceiling.
        ceiling = min(ceiling, reviewer.max_write_value)

    if request.value > ceiling:
        return verdict(
            VerdictKind.BLOCK, "WRITE_CEILING", f"{request.value} is over the {ceiling} limit"
        )
    # An approved line was a person's decision, so it does not use up the run's allowance.
    if approval is None and request.already_written + request.value > ceiling:
        total = request.already_written + request.value
        return verdict(
            VerdictKind.HUMAN, "RUN_CEILING", f"the run would commit {total}, over {ceiling}"
        )
    band = authority.requires_human_above
    if approval is None and band is not None and request.value > band:
        return verdict(
            VerdictKind.HUMAN, "ESCALATION_BAND", f"{request.value} is over the {band} band"
        )
    return verdict(VerdictKind.ALLOW, "WRITE_ALLOWED", "")


class RbacGuardrail:
    name = "rbac"

    async def check(self, request: ActionRequest) -> Verdict:
        return authorise(request)
