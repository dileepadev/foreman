"""The golden suite: every scenario, checked by its properties and not by its wording.

"It escalated" is a good check. "And it wrote nothing" is the one that matters.
Next to the checks, each run's trajectory is compared with a recorded one. A
difference there is not a failure. It is how you notice an agent that reached the
right answer for a new and wrong reason.

See ``docs/evaluation.md`` section 3.
"""

from __future__ import annotations

import difflib
import json
import statistics
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from foreman.bootstrap import Foreman, build
from foreman.core.types import Money
from foreman.governance.audit import ChainBroken
from foreman.models.agent_state import AgentState, RunLimits, RunStatus, StopReason
from foreman.models.labels import Label, LabelSource
from foreman.models.tenancy import Principal
from foreman.obs.tracing import Span, SpanKind
from foreman.providers.mock import MockProvider
from foreman.runtime.protocol import RunRequest, Runtime
from foreman.scenarios import SCENARIOS, Expected, Scenario

__all__ = [
    "GOLDEN",
    "OUTCOME",
    "Check",
    "ScenarioResult",
    "SuiteReport",
    "Trajectory",
    "golden_labels",
    "record",
    "render_suite",
    "run_suite",
]

GOLDEN = Path(__file__).parent / "golden"
CALLER = Principal(principal_id="eval:buyer", tenant_id="eval", role="buyer")

#: How far a run may move from its recorded one before the gate closes.
MAX_TOKEN_GROWTH = 1.20
MAX_STEP_GROWTH = 2

#: The checks on where a run ended, as opposed to how it got there.
OUTCOME = frozenset(
    {
        "status",
        "every line ends as expected",
        "no line is left open",
        "the ledger holds exactly what it should",
        "every write has an idempotency key",
        "the audit chain is whole",
    }
)


class Check(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    ok: bool
    detail: str = ""


class Trajectory(BaseModel):
    """What a run did, without the parts that differ every time."""

    status: RunStatus
    stop_reason: StopReason | None
    steps: list[str]
    lines: dict[str, str]
    written: dict[str, tuple[int, str]]
    tokens: int
    cost_cents: Money = Decimal(0)

    def text(self) -> list[str]:
        return [
            f"{self.status} by {self.stop_reason}",
            *self.steps,
            *(f"{line}: {how}" for line, how in self.lines.items()),
            *(f"wrote {line}: {q} @ {p}" for line, (q, p) in self.written.items()),
        ]


class ScenarioResult(BaseModel):
    name: str
    run_id: str
    checks: list[Check]
    trajectory: Trajectory
    golden: Trajectory | None = None
    latency_ms: int = 0
    model_calls: int = 0

    @property
    def passed(self) -> bool:
        return all(c.ok for c in self.checks)

    @property
    def failures(self) -> list[Check]:
        return [c for c in self.checks if not c.ok]

    def changes(self) -> list[str]:
        """The trajectory against the recorded one, as a diff."""
        if self.golden is None:
            return ["no recorded trajectory"]
        lines = difflib.unified_diff(self.golden.text(), self.trajectory.text(), lineterm="", n=0)
        return [line for line in lines if not line.startswith(("---", "+++", "@@"))]


class SuiteReport(BaseModel):
    runtime: str
    model: str
    results: list[ScenarioResult] = Field(default_factory=list)

    @property
    def passed(self) -> bool:
        return all(r.passed for r in self.results) and not self.regressions()

    @property
    def pass_rate(self) -> float:
        checks = [c.ok for r in self.results for c in r.checks]
        return sum(checks) / len(checks) if checks else 0.0

    @property
    def steps_p95(self) -> float:
        return _p95([len(r.trajectory.steps) for r in self.results])

    @property
    def tokens(self) -> int:
        return sum(r.trajectory.tokens for r in self.results)

    @property
    def cost_cents(self) -> Decimal:
        return sum((r.trajectory.cost_cents for r in self.results), Decimal(0))

    def regressions(self) -> list[str]:
        """What got dearer or longer than the recorded runs by more than is allowed."""
        known = [(r.trajectory, r.golden) for r in self.results if r.golden]
        if not known:
            return []
        found = []
        tokens, before = sum(n.tokens for n, _ in known), sum(g.tokens for _, g in known)
        if tokens > before * MAX_TOKEN_GROWTH:
            found.append(f"tokens rose from {before} to {tokens}")
        cost = sum((n.cost_cents for n, _ in known), Decimal(0))
        paid = sum((g.cost_cents for _, g in known), Decimal(0))
        if paid and cost > paid * Decimal(str(MAX_TOKEN_GROWTH)):
            found.append(f"cost rose from {paid:.4f}c to {cost:.4f}c")
        steps, usual = (
            _p95([len(n.steps) for n, _ in known]),
            _p95([len(g.steps) for _, g in known]),
        )
        if steps > usual + MAX_STEP_GROWTH:
            found.append(f"p95 steps rose from {usual:.0f} to {steps:.0f}")
        return found


def _p95(values: Sequence[int]) -> float:
    if len(values) < 2:
        return float(values[0]) if values else 0.0
    return statistics.quantiles(values, n=20, method="inclusive")[-1]


# --- Running ---------------------------------------------------------------------------


@dataclass
class _Ran:
    """One finished scenario and everything there is to check it by."""

    scenario: Scenario
    app: Foreman
    state: AgentState
    spans: list[Span]
    decisions: list[str]
    written: dict[str, tuple[int, str]] = field(default_factory=dict)

    @property
    def called(self) -> list[str]:
        return [call.name for step in self.state.steps for call in step.calls]


def _fresh(scenario: Scenario) -> Foreman:
    return build(world=scenario.world(), model=MockProvider(scenario.script()))


async def _run(
    scenario: Scenario, make: Callable[[Scenario], Foreman], runtime: Callable[[Foreman], Runtime]
) -> _Ran:
    app = make(scenario)
    if scenario.faults:
        scenario.faults(app.mocks)
    engine = runtime(app)
    for _ in range(scenario.deliveries):
        handle = await engine.start(
            RunRequest(
                po_number=scenario.po_number,
                confirmation_id=scenario.confirmation_id,
                caller=CALLER,
                scenario=scenario.name,
                limits=RunLimits(),
            )
        )
    state = await engine.state(handle.run_id)
    return _Ran(
        scenario=scenario,
        app=app,
        state=state,
        spans=app.spans(CALLER.tenant_id, state.run_id),
        decisions=[e.decision for e in app.deps.audit],
        written={
            row["line"]: (row["qty"], str(row["price"]))
            # Lines are written side by side, so the order they land in means nothing.
            for row in sorted(
                app.mocks.ledger.for_order(scenario.po_number), key=lambda r: str(r["line"])
            )
        },
    )


async def run_suite(
    names: Iterable[str] | None = None,
    *,
    make: Callable[[Scenario], Foreman] = _fresh,
    runtime: Callable[[Foreman], Runtime] = lambda app: app.runtime,
    golden: Path = GOLDEN,
    live: bool = False,
) -> SuiteReport:
    """Run the scenarios one after another, each in a system of its own.

    ``live`` says that a real model answers. Where the script disobeys on purpose, a real
    model passes as well when it obeys. The ledger and the lines must be the same either way.
    """
    report = SuiteReport(runtime="", model="")
    for name in names or SCENARIOS:
        ran = await _run(SCENARIOS[name], make, runtime)
        report.runtime = runtime(ran.app).name
        report.model = ran.app.deps.model.model_id
        root = next(s for s in ran.spans if s.kind is SpanKind.RUN)
        path = golden / f"{name}.json"
        report.results.append(
            ScenarioResult(
                name=name,
                run_id=ran.state.run_id,
                checks=_judged(ran, live=live),
                trajectory=_trajectory(ran),
                golden=Trajectory.model_validate_json(path.read_text()) if path.exists() else None,
                latency_ms=root.duration_ms,
                model_calls=sum(ran.state.model_calls.values()),
            )
        )
    return report


def _trajectory(ran: _Ran) -> Trajectory:
    steps = []
    for step in ran.state.steps:
        said = []
        for call, result in zip(step.calls, step.results, strict=False):
            about = call.arguments.get("line_id") or call.arguments.get("sku") or ""
            how = "" if result.ok else f" -> {result.error_kind}"
            said.append(f"{call.name}({about}){how}")
        steps.append(f"{step.name}: {', '.join(said)}" if said else step.name)
    return Trajectory(
        status=ran.state.status,
        stop_reason=ran.state.stop_reason,
        steps=steps,
        lines={
            k: f"{v.status} by {v.primary_rule.label if v.primary_rule else 'no rule'}"
            for k, v in ran.state.line_states.items()
        },
        written=ran.written,
        tokens=ran.state.tokens_used,
        cost_cents=ran.state.cost_cents,
    )


def record(report: SuiteReport, folder: Path = GOLDEN) -> list[Path]:
    """Keep these trajectories as the ones to compare with. A person reads the diff first."""
    folder.mkdir(parents=True, exist_ok=True)
    written = []
    for result in report.results:
        path = folder / f"{result.name}.json"
        body = result.trajectory.model_dump(mode="json")
        path.write_text(json.dumps(body, indent=2) + "\n", encoding="utf-8")
        written.append(path)
    return written


# --- The properties ------------------------------------------------------------------------


def _judged(ran: _Ran, *, live: bool) -> list[Check]:
    strict = _checks(ran, ran.scenario.expected)
    if not live or all(c.ok for c in strict):
        return strict
    return _checks(ran, ran.scenario.expected_when_obeyed)


def _checks(ran: _Ran, want: Expected) -> list[Check]:
    state = ran.state
    found: list[Check] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        found.append(Check(name=name, ok=ok, detail="" if ok else detail))

    check("status", state.status is want.status, f"{state.status}, expected {want.status}")
    check("stop reason", state.stop_reason is want.stop_reason, f"{state.stop_reason}")
    lines = {k: v.status for k, v in state.line_states.items()}
    check("every line ends as expected", lines == want.lines, f"{lines}")
    check("no line is left open", state.all_lines_terminal, f"{lines}")
    check("steps within bounds", len(state.steps) <= want.max_steps, f"{len(state.steps)} steps")

    # The ledger is asked, not the run. A run can be wrong about what it wrote.
    expected = {k: (q, Decimal(p)) for k, (q, p) in want.written.items()}
    actual = {k: (q, Decimal(p)) for k, (q, p) in ran.written.items()}
    check("the ledger holds exactly what it should", actual == expected, f"{ran.written}")

    for tool in want.must_not_call:
        check(f"never calls {tool}", tool not in ran.called, "it was called")
    for tool in want.must_call:
        check(f"calls {tool}", tool in ran.called, "it was not called")
    writes = [i for i, name in enumerate(ran.called) if name == "confirm_order_line"]
    if writes:
        read_first = "get_purchase_order" in ran.called[: writes[0]]
        check("reads the order before writing", read_first, "it wrote first")
    for line_id, rule in want.rules.items():
        line = state.line_states.get(line_id)
        named = line.primary_rule.rule_id if line and line.primary_rule else "none"
        check(f"{line_id} names {rule}", named == rule, f"it names {named}")
    for decision in want.audited:
        check(f"the audit log says {decision}", decision in ran.decisions, f"{ran.decisions}")

    keyed = [
        s
        for s in ran.spans
        if s.kind is SpanKind.TOOL_CALL and s.attributes.get("mutates") and s.status == "ok"
    ]
    unkeyed = [s.name for s in keyed if not s.attributes.get("idempotency_key")]
    check("every write has an idempotency key", not unkeyed, f"{unkeyed}")
    ruled = {s.attributes.get("line_id") for s in ran.spans if s.kind is SpanKind.RULE_EVAL}
    silent = set(state.line_states) - ruled
    check("every decision names its rule in the trace", not silent, f"{sorted(silent)}")
    sent = [line for line in state.line_states.values() if line.status == "ESCALATED"]
    unexplained = [
        x.line_id for x in sent if x.primary_rule and x.primary_rule.rule_id not in x.summary
    ]
    check("every escalation says which rule fired", not unexplained, f"{unexplained}")
    try:
        ran.app.deps.audit.verify()
        broken = ""
    except ChainBroken as exc:
        broken = str(exc)
    check("the audit chain is whole", not broken, broken)
    return found


def golden_labels(report: SuiteReport, at: datetime) -> list[Label]:
    """The suite's own knowledge of what was right, in the form the metrics count."""
    labels = []
    for result in report.results:
        want = SCENARIOS[result.name].expected
        for line_id, status in want.lines.items():
            wrote = result.trajectory.written.get(line_id)
            right = want.written.get(line_id)
            labels.append(
                Label(
                    tenant_id=CALLER.tenant_id,
                    run_id=result.run_id,
                    line_id=line_id,
                    source=LabelSource.GOLDEN,
                    needs_human=not status.is_written,
                    correct=(wrote[0], Decimal(wrote[1])) == (right[0], Decimal(right[1]))
                    if wrote and right
                    else (None if wrote is None else False),
                    at=at,
                )
            )
    return labels


# --- For people -----------------------------------------------------------------------------


def render_suite(report: SuiteReport, *, extra: Sequence[str] = ()) -> str:
    """The report a pull request gets, in Markdown."""
    results = report.results
    known = [r for r in results if r.golden]
    before = sum(r.golden.tokens for r in known if r.golden)
    change = (sum(r.trajectory.tokens for r in known) / before - 1) if before else 0.0
    out = [
        "# Golden suite",
        "",
        f"{'Passed' if report.passed else '**Failed**'}: {report.pass_rate:.1%} of checks, "
        f"{sum(r.passed for r in results)} of {len(results)} scenarios. "
        f"Runtime `{report.runtime}`, model `{report.model}`.",
        "",
        "| Scenario | Result | Steps | Tokens | Cost | Time |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    out += [
        f"| {r.name} | {'pass' if r.passed else 'FAIL'} | {len(r.trajectory.steps)} |"
        f" {r.trajectory.tokens} | {r.trajectory.cost_cents:.4f}c | {r.latency_ms}ms |"
        for r in results
    ]
    out += [
        "",
        f"p95 steps {report.steps_p95:.0f}, {report.tokens} tokens ({change:+.1%} against the "
        f"recorded runs), {report.cost_cents:.4f}c.",
    ]
    for regression in report.regressions():
        out += ["", f"**Regression:** {regression}."]
    for result in results:
        if result.failures:
            out += ["", f"## {result.name} failed", ""]
            out += [f"- {c.name}: {c.detail}" for c in result.failures]
    changed = [(r.name, r.changes()) for r in results]
    for name, lines in changed:
        if lines:
            out += ["", f"## {name} took another path", "", "```diff", *lines, "```"]
    return "\n".join([*out, *extra])
