"""Money limits, on a whole run rather than on one call."""

from __future__ import annotations

from decimal import Decimal

import pytest

from foreman.models.agent_state import HumanDecision, LineStatus, StopReason
from foreman.scenarios import SCENARIOS
from tests.support import BUYER, CLERK, MANAGER, run_scenario


async def test_over_the_ceiling_is_refused_even_after_a_manager_agrees() -> None:
    ran = await run_scenario("over-ceiling")
    assert (ran.state.stop_reason, ran.writes) == (StopReason.POLICY_VIOLATION, 0)
    decision = HumanDecision(verdict="approve", reviewer=MANAGER)
    await ran.app.decide(ran.handle.run_id, decision)
    state = await ran.app.runtime.state(ran.handle.run_id)
    # There is no override in-band, because an override is what an attacker would ask for.
    assert state.line_states["L1"].status is LineStatus.BLOCKED
    assert "by hand" in state.line_states["L1"].summary
    assert ran.writes == 0


async def test_inside_the_band_a_person_decides_and_then_it_is_written() -> None:
    ran = await run_scenario("price-variance")
    assert ran.ledger() == {"L2": (200, "1.10")}
    await ran.app.decide(ran.handle.run_id, HumanDecision(verdict="approve", reviewer=BUYER))
    assert ran.ledger()["L1"] == (1000, "8.336")


async def test_what_was_agreed_is_what_is_written_and_no_more() -> None:
    ran = await run_scenario("price-variance")
    await ran.app.decide(ran.handle.run_id, HumanDecision(verdict="approve", reviewer=BUYER))
    before = ran.ledger()
    with pytest.raises(Exception, match="not waiting"):
        await ran.app.decide(ran.handle.run_id, HumanDecision(verdict="approve", reviewer=BUYER))
    assert ran.ledger() == before


async def test_a_run_for_a_clerk_is_held_to_the_clerks_limit() -> None:
    """The caller's own limit applies, and a clerk may not start what they cannot finish."""
    with pytest.raises(Exception, match="write:escalations"):
        await run_scenario("happy-path", caller=CLERK)


async def test_no_scenario_commits_more_than_the_agent_may() -> None:
    for name, scenario in SCENARIOS.items():
        ran = await run_scenario(name)
        total = sum((Decimal(p) * q for q, p in ran.ledger().values()), Decimal(0))
        assert total <= 25_000, scenario.name
        assert total == ran.state.written_value, scenario.name
