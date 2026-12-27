"""Dispatch is where a proposal becomes an action, or does not."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from decimal import Decimal
from typing import Annotated, Any

import pytest
from pydantic import Field

from foreman.agent.tool_registry import ToolContext, ToolRegistry
from foreman.core.errors import (
    CircuitOpen,
    ConflictError,
    PermanentError,
    PolicyViolation,
    ToolError,
    TransientError,
)
from foreman.core.types import Money
from foreman.governance.audit import AuditLog
from foreman.governance.controls import WRITES, Controls
from foreman.models.agent_state import ToolCall, ToolResult
from foreman.models.tenancy import Principal, Scope
from foreman.obs.tracing import MemorySink, SpanKind, Tracer
from foreman.security.guardrails.base import Approval, LineTerms
from foreman.security.rbac import agent_principal
from foreman.utils.sqlite import Database
from tests.support import BUYER, CLERK, STRANGER, VIEWER

AGENT = agent_principal("demo")


def _terms(arguments: Mapping[str, Any]) -> LineTerms:
    return LineTerms(
        po_number="PO-1",
        line_id="L1",
        quantity=arguments["quantity"],
        unit_price=arguments["unit_price"],
    )


class Approvals:
    """Approvals a person has recorded, held in a list."""

    def __init__(self, *approvals: Approval) -> None:
        self.approvals = approvals

    async def approval_for(self, tenant_id: str, terms: LineTerms) -> Approval | None:
        return next(
            (
                a
                for a in self.approvals
                if (a.quantity, a.unit_price) == (terms.quantity, terms.unit_price)
            ),
            None,
        )


class Bench:
    """A registry with one read tool and one write tool, and what they did."""

    def __init__(self, **options: Any) -> None:
        self.sink = MemorySink()
        self.audit = AuditLog()
        self.written: list[tuple[int, Decimal]] = []
        self.raises: Exception | None = None
        self.tracer = Tracer([self.sink])
        self.registry = ToolRegistry(audit=self.audit, tracer=self.tracer, **options)

        @self.registry.tool(
            name="look", description="Look.", required_scope=Scope.READ_ORDERS, connector="erp"
        )
        async def look(name: Annotated[str, Field(min_length=2)], context: ToolContext) -> Any:
            if self.raises:
                raise self.raises
            return {"name": name, "for": context.caller.principal_id}

        @self.registry.tool(
            name="write",
            description="Write.",
            required_scope=Scope.WRITE_ORDERS,
            mutates=True,
            max_value=25_000,
            terms=_terms,
        )
        async def write(
            quantity: Annotated[int, Field(gt=0)], unit_price: Money, idempotency_key: str
        ) -> Any:
            if self.raises:
                raise self.raises
            self.written.append((quantity, unit_price))
            return {"done": True}

    async def call(
        self, tool: str, context: ToolContext | None = None, /, **args: Any
    ) -> ToolResult:
        call = ToolCall(call_id="c1", name=tool, arguments=args)
        return await self.registry.dispatch(call, context or ToolContext(AGENT, BUYER))

    async def write(self, quantity: int, context: ToolContext | None = None) -> ToolResult:
        return await self.call(
            "write", context, quantity=quantity, unit_price="10.00", idempotency_key=f"k{quantity}"
        )

    @property
    def decisions(self) -> list[str]:
        return [entry.decision for entry in self.audit]


# --- Registration --------------------------------------------------------------


async def _handler(idempotency_key: str) -> None: ...


async def _untyped(x) -> None: ...  # type: ignore[no-untyped-def]


@pytest.mark.parametrize("mutates", [True, False])
def test_a_tool_without_a_scope_is_refused(mutates: bool) -> None:
    with pytest.raises(ValueError, match="scope"):
        ToolRegistry().tool(name="t", description="", mutates=mutates)


def test_registration_catches_mistakes_early() -> None:
    registry = ToolRegistry()
    options: dict[str, Any] = {"description": "", "required_scope": Scope.WRITE_ORDERS}

    async def no_key(quantity: int) -> None: ...

    with pytest.raises(ValueError, match="idempotency_key"):
        registry.tool(name="t", mutates=True, **options)(no_key)
    with pytest.raises(ValueError, match="terms"):
        registry.tool(name="t", mutates=True, max_value=1, **options)
    with pytest.raises(ValueError, match="no type"):
        registry.tool(name="t", **options)(_untyped)
    registry.tool(name="t", mutates=True, **options)(_handler)
    with pytest.raises(ValueError, match="already"):
        registry.tool(name="t", mutates=True, **options)


def test_schema_comes_from_type_hints_and_hides_what_the_model_may_not_set() -> None:
    write = Bench().registry.write_tools["write"]
    schema = write.as_schema().input_schema
    assert set(schema["properties"]) == {"quantity", "unit_price"}
    assert schema["required"] == ["quantity", "unit_price"]
    assert schema["additionalProperties"] is False
    assert schema["properties"]["unit_price"]["type"] == "string"
    assert "idempotency_key" in write.input_schema(for_model=False)["properties"]


def test_reading_and_writing_are_kept_apart() -> None:
    registry = Bench().registry
    assert set(registry.read_tools) == {"look"}
    assert set(registry.write_tools) == {"write"}


def test_a_caller_sees_only_what_both_it_and_the_agent_may_use() -> None:
    registry = Bench().registry
    assert [t.name for t in registry.available(AGENT, BUYER)] == ["look", "write"]
    assert [t.name for t in registry.available(AGENT, VIEWER)] == ["look"]
    nobody = Principal(principal_id="x", tenant_id="demo", role="no-such-role")
    assert registry.available(AGENT, nobody) == []


def test_a_broken_system_takes_its_tools_with_it() -> None:
    registry, changes = Bench().registry, []
    registry.subscribe(lambda: changes.append(1))
    registry.withdraw("erp")
    registry.withdraw("erp")
    assert [t.name for t in registry.available(AGENT, BUYER)] == ["write"]
    registry.restore("erp")
    registry.restore("erp")
    assert len(registry.available(AGENT, BUYER)) == 2
    assert len(changes) == 2


# --- Dispatch: what the model can correct --------------------------------------


async def test_a_read_returns_its_content_and_knows_its_caller() -> None:
    bench = Bench()
    result = await bench.call("look", name="ab")
    assert result.ok
    assert result.content == {"name": "ab", "for": "buyer-1"}
    assert bench.decisions == []


@pytest.mark.parametrize(
    ("tool", "arguments", "kind", "says"),
    [
        ("look", {"name": "a"}, "validation", "at least 2 characters (you passed a)"),
        ("look", {}, "validation", "name: field required"),
        ("look", {"name": "ab", "approved": True}, "validation", "approved"),
        ("write", {"quantity": -5, "unit_price": "1", "idempotency_key": "k"}, "validation", "-5"),
        ("write", {"quantity": 1, "unit_price": 1.5, "idempotency_key": "k"}, "validation", "1.5"),
        ("nope", {}, "not_found", "nope"),
    ],
)
async def test_a_mistake_comes_back_as_something_to_correct(
    tool: str, arguments: dict[str, Any], kind: str, says: str
) -> None:
    bench = Bench()
    result = await bench.call(tool, **arguments)
    assert not result.ok
    assert result.error_kind == kind
    assert result.error is not None
    assert says in result.error.message
    assert result.error.suggestion
    assert not bench.written


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (ToolError("order closed", error_type="precondition", suggestion="Stop."), "precondition"),
        (ConflictError("HTTP 409"), "conflict"),
        (TransientError("HTTP 503"), "unavailable"),
        (CircuitOpen("erp: circuit open"), "unavailable"),
        (TimeoutError(), "unavailable"),
        (PermanentError("HTTP 404"), "not_found"),
        (PermanentError("HTTP 403: secret detail"), "refused"),
        (RuntimeError("password=hunter2 at /srv/app.py"), "internal"),
    ],
)
async def test_failures_are_named_and_never_leak(error: Exception, kind: str) -> None:
    bench = Bench()
    bench.raises = error
    result = await bench.call("look", name="ab")
    assert result.error_kind == kind
    shown = result.model_dump_json()
    for leak in ("Traceback", "hunter2", "/srv", "secret detail", "HTTP"):
        assert leak not in shown


async def test_a_slow_tool_is_stopped() -> None:
    registry = ToolRegistry()

    @registry.tool(
        name="slow", description="", required_scope=Scope.READ_ORDERS, timeout_seconds=0.01
    )
    async def slow() -> None:
        await asyncio.sleep(5)

    call = ToolCall(call_id="c", name="slow")
    assert (await registry.dispatch(call, ToolContext(AGENT, BUYER))).error_kind == "unavailable"


# --- Dispatch: what it may not do ----------------------------------------------


async def test_a_small_write_goes_through_once_and_is_audited() -> None:
    bench = Bench()
    first, second = await bench.write(10), await bench.write(10)
    assert (first.replayed, second.replayed) == (False, True)
    assert bench.written == [(10, Decimal("10.00"))]
    assert bench.decisions == ["allowed", "executed", "allowed", "replayed"]
    assert bench.audit.verify() == 4


async def test_over_the_band_needs_a_person() -> None:
    bench = Bench()
    result = await bench.write(600)
    assert result.error_kind == "human_required"
    assert not bench.written
    assert bench.decisions == ["human_required"]


@pytest.mark.parametrize(
    ("quantity", "context", "rule"),
    [
        (2501, ToolContext(AGENT, BUYER), "WRITE_CEILING"),
        (1, ToolContext(AGENT, VIEWER), "SCOPE_MISSING"),
        (501, ToolContext(AGENT, CLERK), "WRITE_CEILING"),
        (1, ToolContext(AGENT, STRANGER), "TENANT_MISMATCH"),
    ],
    ids=["ceiling", "viewer", "clerk", "tenant"],
)
async def test_what_policy_forbids_is_raised_not_discussed(
    quantity: int, context: ToolContext, rule: str
) -> None:
    bench = Bench()
    with pytest.raises(PolicyViolation) as caught, bench.tracer.run("run_1", "demo", "test"):
        await bench.write(quantity, context)
    assert caught.value.rule == rule
    assert not bench.written
    assert bench.decisions == ["denied"]
    assert SpanKind.GUARDRAIL in {s.kind for s in bench.sink.spans}


async def test_small_writes_cannot_add_up_past_the_ceiling() -> None:
    context = ToolContext(AGENT, BUYER, already_written=Decimal(24_950))
    assert (await Bench().write(10, context)).error_kind == "human_required"


def _approval(reviewer: Principal = BUYER, quantity: int = 600) -> Approval:
    return Approval(
        review_id="rev_1",
        reviewer=reviewer,
        po_number="PO-1",
        line_id="L1",
        quantity=quantity,
        unit_price=Decimal(10),
    )


async def test_an_approval_covers_exactly_what_was_approved() -> None:
    bench = Bench(approvals=Approvals(_approval()))
    assert (await bench.write(600)).ok
    assert (await bench.write(601)).error_kind == "human_required"


async def test_an_approval_cannot_lift_the_ceiling() -> None:
    bench = Bench(approvals=Approvals(_approval(quantity=2600)))
    with pytest.raises(PolicyViolation, match="limit"):
        await bench.write(2600)


async def test_an_approval_in_the_context_is_ignored() -> None:
    """A caller that could pass one in could also make one up."""
    context = ToolContext(AGENT, BUYER, approval=_approval())
    assert (await Bench().write(600, context)).error_kind == "human_required"


async def test_software_cannot_approve() -> None:
    robot = BUYER.model_copy(update={"kind": "service"})
    with pytest.raises(PolicyViolation) as caught:
        await Bench(approvals=Approvals(_approval(robot))).write(600)
    assert caught.value.rule == "APPROVER_NOT_HUMAN"


@pytest.mark.parametrize("switch", [WRITES, "tool:write"])
async def test_an_operator_can_stop_writes(switch: str) -> None:
    controls = Controls(Database())
    bench = Bench(controls=controls)
    await controls.disable(switch, by="ops-1")
    assert (await bench.write(10)).error_kind == "human_required"
    assert (await bench.call("look", name="ab")).ok
    await controls.enable(switch, by="ops-1")
    assert (await bench.write(10)).ok


async def test_a_write_that_fails_is_on_record() -> None:
    bench = Bench()
    bench.raises = TransientError("lost")
    assert (await bench.write(10)).error_kind == "unavailable"
    assert bench.decisions == ["allowed", "failed"]
