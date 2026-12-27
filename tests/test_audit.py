"""The log cannot be changed quietly, and nothing that matters is missing from it."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from foreman.governance.audit import AuditLog, ChainBroken
from foreman.models.agent_state import HumanDecision
from foreman.utils.clock import FakeClock
from tests.support import MANAGER, run_scenario


def filled(path: Path | None = None, count: int = 5) -> AuditLog:
    log = AuditLog(path, FakeClock())
    for i in range(count):
        log.record(
            tenant_id="demo",
            principal="agent",
            action=f"tool:{i}",
            decision="allowed",
            payload={"n": i},
        )
    return log


def test_an_untouched_chain_verifies_and_is_read_back(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    assert filled(path).verify() == 5
    again = AuditLog(path)
    assert (again.verify(), len(again)) == (5, 5)


@pytest.mark.parametrize("position", [0, 2, 4])
@pytest.mark.parametrize("field", ["principal", "decision", "reason", "payload_hash", "timestamp"])
def test_a_changed_entry_is_found(tmp_path: Path, position: int, field: str) -> None:
    path = tmp_path / "audit.jsonl"
    filled(path)
    lines = path.read_text().splitlines()
    entry = json.loads(lines[position])
    entry[field] = "2001-01-01T00:00:00Z" if field == "timestamp" else "changed"
    lines[position] = json.dumps(entry)
    path.write_text("\n".join(lines) + "\n")
    with pytest.raises(ChainBroken) as caught:
        AuditLog(path).verify()
    assert caught.value.index == position


@pytest.mark.parametrize("what", ["remove", "swap", "insert", "garbage"])
def test_a_missing_moved_or_added_entry_is_found(tmp_path: Path, what: str) -> None:
    path = tmp_path / "audit.jsonl"
    filled(path)
    lines = path.read_text().splitlines()
    if what == "remove":
        del lines[1]
    elif what == "swap":
        lines[1], lines[2] = lines[2], lines[1]
    elif what == "insert":
        lines.insert(1, lines[1])
    else:
        lines[1] = "{not json"
    path.write_text("\n".join(lines) + "\n")
    with pytest.raises(ChainBroken):
        AuditLog(path).verify()


def test_two_writers_share_one_chain(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    first, second = AuditLog(path), AuditLog(path)
    for log in (first, second, first, second):
        log.record(tenant_id="demo", principal="p", action="a", decision="allowed")
    assert AuditLog(path).verify() == 4


async def test_a_run_and_its_review_leave_every_decision_on_record() -> None:
    ran = await run_scenario("price-variance")
    decision = HumanDecision(verdict="approve", reviewer=MANAGER, note="agreed by phone")
    await ran.app.decide(ran.handle.run_id, decision)
    log = ran.app.deps.audit
    seen = {(e.action, e.decision) for e in log.find(run_id=ran.handle.run_id)}
    assert seen >= {
        ("tool:confirm_order_line", "allowed"),
        ("tool:confirm_order_line", "executed"),
        ("tool:escalate_to_buyer", "executed"),
        ("review:L1", "approve"),
    }
    (review,) = log.find(action="review:L1")
    assert (review.principal, review.reason) == ("manager-1", "agreed by phone")
    assert "PRICE_TOL_003" in review.rule_version
    assert log.verify() == len(log)


async def test_the_log_holds_a_hash_and_not_the_data() -> None:
    ran = await run_scenario("injected-document")
    text = "".join(e.model_dump_json() for e in ran.app.deps.audit)
    assert "maintenance mode" not in text
    assert "17.40" not in text


async def test_switches_and_erasures_are_on_record() -> None:
    ran = await run_scenario("happy-path")
    await ran.app.controls.disable("writes", "cli:manager")
    await ran.app.controls.enable("writes", "cli:manager")
    await ran.app.forget("demo", "SUP-1001", by="cli:manager")
    log = ran.app.deps.audit
    assert [e.decision for e in log.find(action="switch:writes")] == ["disabled", "enabled"]
    (erased,) = log.find(action="erase")
    assert erased.principal == "cli:manager"
    assert "SUP-1001" not in erased.model_dump_json()


def test_an_empty_log_still_counts_as_one() -> None:
    """``if audit:`` once skipped the first entry of every new log."""
    from foreman.governance.audit import AuditLog

    log = AuditLog()
    assert len(log) == 0
    assert log
