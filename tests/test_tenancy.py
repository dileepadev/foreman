"""One tenant sees nothing of another, at every layer that keeps anything."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from foreman.agent.tool_registry import ToolContext
from foreman.bootstrap import Foreman, Paths
from foreman.core.errors import PermanentError, PolicyViolation
from foreman.models.agent_state import HumanDecision, ToolCall
from foreman.runtime.store import RunNotFound
from foreman.scenarios import SCENARIOS
from foreman.security.guardrails.base import LineTerms
from foreman.security.rbac import agent_principal
from tests.support import BUYER, MANAGER, STRANGER, Ran, run_scenario

Look = Callable[[Foreman, str, str], Awaitable[Any]]


async def _graph(app: Foreman, tenant: str, run_id: str) -> Any:
    """What is stored. Asking for communities would build the tenant's own graph first."""
    return await app.graph.mentions_entity(tenant, "SUP-1002")


async def _search(app: Foreman, tenant: str, run_id: str) -> Any:
    """What the index holds, without the step that would fill it for a new tenant."""
    return await app.library.retriever.search(
        MANAGER.model_copy(update={"tenant_id": tenant}), "price tolerance"
    )


LAYERS: dict[str, Look] = {
    "runs": lambda a, t, r: a.deps.store.runs(t),
    "reviews": lambda a, t, r: a.deps.reviews.items(t),
    "labels": lambda a, t, r: a.labels.all(t),
    "memory": lambda a, t, r: a.deps.episodic.note(t, "SUP-1002"),
    "traces": lambda a, t, r: asyncio.to_thread(a.spans, t, r),
    "graph": _graph,
    "index": _search,
}


@pytest.fixture
async def ran(tmp_path: Path) -> Ran:
    ran = await run_scenario("price-variance", paths=Paths.under(tmp_path))
    await ran.app.decide(ran.handle.run_id, HumanDecision(verdict="approve", reviewer=BUYER))
    await ran.app.graph.rebuild("demo")
    return ran


@pytest.mark.parametrize("layer", LAYERS)
async def test_another_tenant_finds_nothing(ran: Ran, layer: str) -> None:
    look = LAYERS[layer]
    assert await look(ran.app, "demo", ran.handle.run_id), "there is something to find"
    assert not await look(ran.app, "other", ran.handle.run_id)


async def test_a_known_id_does_not_help(ran: Ran) -> None:
    (item,) = await ran.app.deps.reviews.items("demo")
    assert await ran.app.deps.reviews.get("other", item.review_id) is None
    with pytest.raises(RunNotFound):
        await ran.app.deps.store.load(ran.handle.run_id, tenant_id="other")
    with pytest.raises(PermanentError):
        await ran.app.decide(ran.handle.run_id, HumanDecision(verdict="reject", reviewer=STRANGER))


async def test_the_agent_of_one_tenant_cannot_act_for_another(ran: Ran) -> None:
    call = ToolCall(call_id="1", name="get_purchase_order", arguments={"po_number": "PO-1002"})
    with pytest.raises(PolicyViolation) as caught:
        await ran.app.registry.dispatch(call, ToolContext(agent_principal("demo"), STRANGER))
    assert caught.value.rule == "TENANT_MISMATCH"


async def test_an_approval_does_not_cross_over(ran: Ran) -> None:
    (item,) = await ran.app.deps.reviews.items("demo")
    terms = LineTerms(
        po_number=item.po_number, line_id="L1", quantity=1000, unit_price=Decimal("8.336")
    )
    assert await ran.app.deps.reviews.approval_for("demo", terms)
    assert await ran.app.deps.reviews.approval_for("other", terms) is None


async def test_the_same_key_in_two_tenants_is_two_writes(ran: Ran) -> None:
    """Otherwise one tenant could learn that another had confirmed a line."""
    arguments = {
        "po_number": "PO-1002",
        "line_id": "L2",
        "confirmed_quantity": 200,
        "confirmed_unit_price": "1.10",
        "idempotency_key": "shared-key-0123456789",
    }
    results = []
    for caller in (BUYER, STRANGER):
        context = ToolContext(agent_principal(caller.tenant_id), caller)
        call = ToolCall(call_id="1", name="confirm_order_line", arguments=arguments)
        results.append(await ran.app.registry.dispatch(call, context))
    keys = await asyncio.to_thread(
        ran.app.database.query, "SELECT key FROM idempotency WHERE key LIKE '%shared-key%'"
    )
    assert {k.partition("/")[0] for (k,) in keys} <= {"demo", "other"}
    assert len(keys) == len({k for (k,) in keys})


async def test_erasing_in_one_tenant_leaves_the_other(tmp_path: Path) -> None:
    ran = await run_scenario("happy-path", paths=Paths.under(tmp_path))
    await run_scenario("happy-path", caller=STRANGER, app=ran.app)
    await ran.app.forget("demo", "SUP-1001", by="t")
    assert await ran.app.deps.store.runs("demo") == []
    assert len(await ran.app.deps.store.runs("other")) == 1


def test_every_scenario_can_be_run_by_more_than_one_tenant() -> None:
    assert len({s.po_number for s in SCENARIOS.values()}) == len(SCENARIOS)
