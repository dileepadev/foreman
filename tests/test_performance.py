"""The speeds the specification promises: a run of twelve lines, and a single tool call.

A promise about the program and not about the machine: a round that something else on the
machine has slowed down is measured again. Slow code is slow in every round.
"""

from __future__ import annotations

import time

from foreman.bootstrap import Foreman, build
from foreman.models.agent_state import RunStatus
from foreman.obs.tracing import SpanKind
from foreman.runtime.protocol import RunRequest
from foreman.scenarios import many_orders
from tests.support import BUYER, p95, quickest

RUNS = 21


async def _work_through(lines: int) -> tuple[Foreman, list[float]]:
    # The portal allows ten requests a second. Waiting for it is not our work.
    app = build(world=many_orders(RUNS, lines=lines), portal_requests_per_minute=60_000)
    taken = []
    for i in range(RUNS):
        number = str(50_000 + i)
        request = RunRequest(po_number=f"PO-{number}", confirmation_id=f"C-{number}", caller=BUYER)
        began = time.perf_counter()
        handle = await app.runtime.start(request)
        taken.append(time.perf_counter() - began)
        assert handle.status in (RunStatus.COMPLETED, RunStatus.ESCALATED)
        assert len((await app.runtime.state(handle.run_id)).line_states) == lines
    return app, taken


async def test_a_run_of_twelve_lines_is_quick_enough() -> None:
    async def round_() -> float:
        return p95((await _work_through(12))[1])

    assert await quickest(round_, below=2.0) < 2.0


async def test_a_tool_call_is_quick_enough() -> None:
    """Small orders. Twelve writes that start together also wait for each other."""

    async def round_() -> float:
        app, _ = await _work_through(2)
        tools = [
            span.duration_ms
            for summary in await app.deps.store.runs(limit=RUNS)
            for span in app.spans(BUYER.tenant_id, summary.run_id)
            if span.kind is SpanKind.TOOL_CALL
        ]
        assert len(tools) >= RUNS * 4
        return p95(tools)

    assert await quickest(round_, below=50) < 50
