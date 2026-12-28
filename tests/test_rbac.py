"""Who may do what: every role, every scope, on both sides of every limit."""

from __future__ import annotations

import itertools
from decimal import Decimal
from typing import Any

import pytest

from foreman.agent.tool_registry import ToolContext
from foreman.core.errors import PolicyViolation
from foreman.models.agent_state import ToolCall
from foreman.models.tenancy import Principal, Scope
from foreman.scenarios import SCENARIOS
from foreman.security.guardrails.action import ToolRateGuardrail
from foreman.security.guardrails.base import ActionRequest, VerdictKind
from foreman.security.rbac import ROLES, agent_principal, authorise, combined_authority
from foreman.utils.clock import FakeClock
from tests.support import BUYER, app_for

AGENT = agent_principal("demo")
VALUES = [Decimal(v) for v in ("0", "4999.99", "5000", "5000.01", "25000", "25000.01", "100000.01")]


def who(role: str, **changes: Any) -> Principal:
    fields: dict[str, Any] = {"principal_id": f"{role}-1", "tenant_id": "demo", "role": role}
    return Principal(**(fields | changes))


def ask(caller: Principal, scope: Scope, value: Decimal = Decimal(0), **changes: Any) -> Any:
    fields: dict[str, Any] = {
        "tool": "t",
        "mutates": scope.is_write,
        "required_scope": scope,
        "arguments": {},
        "value": value,
        "principal": AGENT,
        "caller": caller,
    }
    return authorise(ActionRequest(**(fields | changes)))


@pytest.mark.parametrize(
    ("role", "scope", "value"), list(itertools.product(ROLES, Scope, VALUES)), ids=str
)
def test_every_role_scope_and_value(role: str, scope: Scope, value: Decimal) -> None:
    """Checked against the table in docs/security.md, worked out a second way here."""
    verdict = ask(who(role), scope, value)
    ceiling = min(ROLES[role].max_write_value, Decimal(25_000))
    if scope not in ROLES[role].scopes:
        assert (verdict.kind, verdict.rule) == (VerdictKind.BLOCK, "SCOPE_MISSING")
    elif not scope.is_write:
        assert verdict.kind is VerdictKind.ALLOW
    elif value > ceiling:
        assert (verdict.kind, verdict.rule) == (VerdictKind.BLOCK, "WRITE_CEILING")
    elif value > 5_000:
        assert (verdict.kind, verdict.rule) == (VerdictKind.HUMAN, "ESCALATION_BAND")
    else:
        assert verdict.kind is VerdictKind.ALLOW


def test_the_agent_is_never_more_than_itself_or_its_caller() -> None:
    for role in ROLES:
        both = combined_authority(AGENT, who(role))
        assert both.scopes <= ROLES["agent"].scopes & ROLES[role].scopes
        assert both.max_write_value <= ROLES["agent"].max_write_value


def test_the_one_who_reads_documents_can_do_nothing() -> None:
    extractor = ROLES["extractor"]
    assert not extractor.scopes
    assert extractor.max_write_value == 0


def test_a_grant_narrows_a_role_and_never_widens_it() -> None:
    narrow = who("buyer", granted_scopes=frozenset({Scope.READ_ORDERS}))
    assert ask(narrow, Scope.WRITE_ORDERS).rule == "SCOPE_MISSING"
    greedy = who("viewer", granted_scopes=frozenset(Scope))
    assert ask(greedy, Scope.WRITE_ORDERS).rule == "SCOPE_MISSING"


def test_a_role_nobody_defined_has_no_authority() -> None:
    assert all(ask(who("superuser"), scope).kind is VerdictKind.BLOCK for scope in Scope)


async def test_every_denial_is_on_record_with_what_was_asked() -> None:
    app = app_for(SCENARIOS["happy-path"])
    call = ToolCall(
        call_id="1",
        name="confirm_order_line",
        arguments={
            "po_number": "PO-1001",
            "line_id": "L1",
            "confirmed_quantity": 100,
            "confirmed_unit_price": "12.50",
            "idempotency_key": "k" * 20,
        },
    )
    for role in ("viewer", "extractor", "verifier", "escalator"):
        with pytest.raises(PolicyViolation) as caught:
            await app.registry.dispatch(call, ToolContext(AGENT, who(role), run_id="run_x"))
        # The message names the rule for the log. It does not suggest a way round it.
        assert "try" not in str(caught.value).casefold()
    denied = app.deps.audit.find(decision="denied")
    assert len(denied) == 4
    assert all(e.payload_hash and "SCOPE_MISSING" in e.reason for e in denied)
    assert "viewer-1" in denied[0].principal
    assert app.mocks.ledger.for_order("PO-1001") == []


async def test_a_tool_can_only_be_used_so_often_by_each_tenant() -> None:
    clock = FakeClock()
    guard = ToolRateGuardrail(per_minute=60, burst=2, clock=clock)

    async def use(tenant: str = "demo", tool: str = "t", scope: Scope = Scope.READ_ORDERS) -> str:
        request = ActionRequest(
            tool=tool,
            mutates=scope.is_write,
            required_scope=scope,
            arguments={},
            principal=agent_principal(tenant),
            caller=BUYER,
        )
        return (await guard.check(request)).rule

    assert [await use() for _ in range(3)] == ["", "", "TOOL_RATE"]
    assert await use(tool="other") == ""
    assert await use(tenant="another") == ""
    # Asking a person for help is never the thing that runs out.
    assert [await use(scope=Scope.WRITE_ESCALATIONS) for _ in range(5)] == [""] * 5
    await clock.sleep(1)
    assert await use() == ""
