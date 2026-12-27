"""Small versions of what ``scripts/load_test.py`` does at length."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

from foreman.scenarios import many_orders

SCRIPT = Path(__file__).parents[1] / "scripts" / "load_test.py"


@pytest.fixture(scope="module")
def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("load_test", SCRIPT)
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["load_test"] = module
    spec.loader.exec_module(module)
    return module


def test_generated_orders_share_nothing_and_some_need_a_person() -> None:
    world = many_orders(8)
    assert len(world.orders) == 8
    skus = [line.sku for order in world.orders.values() for line in order.lines]
    assert len(skus) == len(set(skus)) == 16
    big = [
        number
        for number, order in world.orders.items()
        if any(line.quantity == 1000 for line in order.lines)
    ]
    assert big == ["PO-50000", "PO-50004"]


@pytest.mark.parametrize("name", ["lost_answers", "lost_then_down"])
async def test_a_lost_answer_is_neither_written_twice_nor_kept_quiet(
    load: ModuleType, tmp_path: Path, name: str
) -> None:
    found = await getattr(load, name)(tmp_path)
    # Twice, missing and silent are the ones that must hold on any machine at any speed.
    assert found.twice == found.missing == 0
    assert not [p for p in found.failures if "written" in p or "lost" in p]


async def test_a_portal_that_says_slow_down_does_not_fail_a_run(
    load: ModuleType, tmp_path: Path
) -> None:
    """Five 429s in a row used to open the breaker, and every run after that failed."""
    app = load.system(tmp_path, 4, portal_requests_per_minute=6000)
    app.mocks.portal.faults.append(
        load.Fault(kind="status", status=429, retry_after="0.01", times=8)
    )
    await load.drive(app, range(4), at_once=4)
    runs = await app.deps.store.runs(limit=10)
    assert {r.status.value for r in runs} <= {"COMPLETED", "ESCALATED"}
    assert len(runs) == 4
