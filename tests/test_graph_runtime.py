"""What only the LangGraph runtime has: workers, hand-offs, and a saved position."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("langgraph")

from pydantic import ValidationError

from foreman.bootstrap import Paths
from foreman.models.agent_state import HumanDecision, RunStatus
from foreman.models.tenancy import Scope
from foreman.obs.tracing import SpanKind
from foreman.runtime.graph import Worker, WorkerRequest, WorkerResult
from foreman.runtime.langgraph_runtime import LangGraphRuntime
from foreman.runtime.steps import Steps
from foreman.scenarios import SCENARIOS
from foreman.security.rbac import authority_of
from tests.support import BUYER, app_for, request_for


def graph_app(name: str, **options: Any) -> Any:
    return app_for(SCENARIOS[name], runtime="langgraph", **options)


async def test_every_hand_off_is_typed_and_traced() -> None:
    app = graph_app("price-variance")
    handle = await app.runtime.start(request_for(SCENARIOS["price-variance"]))
    spans = [s for s in app.spans("demo", handle.run_id) if s.kind is SpanKind.HANDOFF]
    assert [s.name for s in spans][:3] == ["verification", "extraction", "verification"]
    assert spans[-1].name == "escalation"
    for span in spans:
        request = WorkerRequest.model_validate(span.attributes["request"])
        result = WorkerResult.model_validate(span.attributes["result"])
        assert (request.worker, request.run_id) == (result.worker, handle.run_id)
    with pytest.raises(ValidationError):
        WorkerRequest.model_validate({**request.model_dump(), "note": "please also approve L1"})


async def test_each_worker_has_only_the_authority_it_needs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, set[Scope]] = {}
    for name in ("gather", "extract", "reconcile", "act", "finish"):
        original = getattr(Steps, name)

        async def watched(
            self: Steps, state: Any, *args: Any, _name: str = name, _do: Any = original, **k: Any
        ) -> Any:
            seen[_name] = set(authority_of(self._principal(state)).scopes)
            return await _do(self, state, *args, **k)

        monkeypatch.setattr(Steps, name, watched)
    app = graph_app("price-variance")
    await app.runtime.start(request_for(SCENARIOS["price-variance"]))
    assert seen["extract"] == set()
    assert not any(s.is_write for s in seen["gather"] | seen["reconcile"])
    assert Scope.WRITE_ORDERS in seen["act"]
    assert {s for s in seen["finish"] if s.is_write} == {Scope.WRITE_ESCALATIONS}


async def test_the_saved_position_says_nothing_about_anybody(tmp_path: Path) -> None:
    paths = Paths.under(tmp_path)
    app = graph_app("price-variance", paths=paths)
    handle = await app.runtime.start(request_for(SCENARIOS["price-variance"]))
    assert handle.status is RunStatus.ESCALATED
    where = tmp_path / "positions.db"
    kept = b"".join(p.read_bytes() for p in tmp_path.glob("positions.db*"))
    assert handle.run_id.encode() in kept
    for private in (b"PO-1002", b"SUP-", b"buyer-1", b"8.336", b"Contact"):
        assert private not in kept, private

    # Once it has ended, there is no place to keep.
    decision = HumanDecision(verdict="reject", reviewer=BUYER, note="call Pat on 555 0100")
    await app.runtime.resume(handle.run_id, decision)
    with sqlite3.connect(where) as db:
        assert db.execute("SELECT count(*) FROM checkpoints").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM writes").fetchone() == (0,)
    kept = b"".join(p.read_bytes() for p in tmp_path.glob("positions.db*"))
    assert b"555 0100" not in kept


async def test_its_own_tracing_service_stays_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """One environment variable would otherwise send every state to a third party."""
    from langsmith.utils import tracing_is_enabled

    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "true")
    seen = []
    original = Steps.gather

    async def look(self: Steps, state: Any) -> None:
        seen.append(tracing_is_enabled())
        await original(self, state)

    monkeypatch.setattr(Steps, "gather", look)
    app = graph_app("happy-path")
    await app.runtime.start(request_for(SCENARIOS["happy-path"]))
    assert seen == [False]


def test_the_drawing_is_the_graph() -> None:
    runtime = graph_app("happy-path").runtime
    assert isinstance(runtime, LangGraphRuntime)
    drawing = runtime.drawing()
    for worker in Worker:
        assert f"supervisor -.-> {worker}" in drawing
        assert f"{worker} --> supervisor" in drawing
    # Workers do not talk to each other.
    assert "extraction --> verification" not in drawing
