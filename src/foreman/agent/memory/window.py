"""The context window, rebuilt on every step inside a budget.

Each segment has its own allowance and is compressed on its own when it runs over.
Truncating the whole prompt from the top would remove the constraints first, which
is how an agent suddenly forgets its rules.

See ``docs/memory.md`` section 2.
"""

from __future__ import annotations

from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict, Field

from foreman.agent.memory.compaction import extractive_summary
from foreman.agent.memory.working import project_state, protected_facts
from foreman.agent.prompts import prompt
from foreman.core.errors import ForemanError
from foreman.core.jsonsafe import dumps
from foreman.models.agent_state import AgentState, AgentStep, ToolCall, ToolResult
from foreman.models.knowledge import Passage
from foreman.providers.base import Message, estimate_tokens
from foreman.security.injection import delimit

__all__ = ["Window", "WindowBudget", "WindowOverflow", "assemble", "policy_summary"]


class WindowOverflow(ForemanError):  # noqa: N818
    """What must not be compressed does not fit. The run goes to a person."""


class WindowBudget(BaseModel):
    """Tokens per segment. The numbers are configuration. Having them is not."""

    model_config = ConfigDict(frozen=True)

    system: int = Field(default=900, gt=0)
    policy: int = Field(default=300, gt=0)
    task: int = Field(default=200, gt=0)
    state: int = Field(default=3000, gt=0)
    protected: int = Field(default=4000, gt=0)
    retrieved: int = Field(default=2000, gt=0)
    observation: int = Field(default=1000, gt=0)
    #: Kept free for the answer. No segment may use it.
    reserve: int = Field(default=1000, gt=0)

    @property
    def total(self) -> int:
        return sum(self.model_dump().values())


class Window(BaseModel):
    messages: list[Message]
    tokens: dict[str, int]
    #: Segments that had to be compressed on this step.
    compacted: list[str]


def policy_summary(state: AgentState) -> str:
    """The rules that fired on this order, in words. Not the whole policy."""
    fired = {
        r.label: r.description
        for line in state.line_states.values()
        for r in line.rules_fired
        if r.outcome is not None and line.outcome is r.outcome
    }
    rows = [f"- {label}: {text}" for label, text in sorted(fired.items())]
    return f"Policy v{state.policy_version}. Rules behind the decisions below:\n" + "\n".join(rows)


def _observation(step: AgentStep | None) -> str:
    if step is None or not step.results:
        return "Nothing yet."
    return "\n".join(_describe(c, r) for c, r in zip(step.calls, step.results, strict=False))


def _describe(call: ToolCall, result: ToolResult) -> str:
    line = call.arguments.get("line_id")
    name = f"{result.tool}({line})" if line else result.tool
    if result.ok:
        return f"{name}: ok {dumps(result.content or {})}"
    error = result.error
    detail = f"{error.message}. {error.suggestion}" if error else ""
    return f"{name}: {result.error_kind}. {detail}"


def assemble(
    state: AgentState,
    *,
    passages: Sequence[Passage] = (),
    budget: WindowBudget | None = None,
) -> Window:
    """Build the prompt for one step from the state, never from the last prompt."""
    budget = budget or WindowBudget()
    compacted: list[str] = []
    tokens: dict[str, int] = {}

    def fit(name: str, text: str, limit: int, *shorter: str) -> str:
        """The first version that fits, or a refusal when none does."""
        for index, candidate in enumerate((text, *shorter)):
            if estimate_tokens(candidate) <= limit:
                if index:
                    compacted.append(name)
                tokens[name] = estimate_tokens(candidate)
                return candidate
        raise WindowOverflow(f"{name} needs {estimate_tokens(text)} tokens and may use {limit}")

    system = fit("system", prompt("order_agent").text, budget.system)
    protected = fit("protected", dumps(protected_facts(state)), budget.protected)
    task = fit(
        "task",
        f"Resolve every pending line of order {state.po_number} against confirmation "
        f"{state.confirmation_id}.",
        budget.task,
    )
    policy_text = policy_summary(state)
    policy_text = fit(
        "policy",
        policy_text,
        budget.policy,
        f"Policy v{state.policy_version}. See `why` on each line.",
    )
    facts = fit(
        "state",
        dumps(project_state(state)),
        budget.state,
        dumps(project_state(state, detail_resolved=False)),
        *(dumps(project_state(state, detail_resolved=False, at_most=n)) for n in (20, 10, 5, 1)),
    )
    quoted = [
        (p.citation, f"{p.title}, {p.heading} ({p.effective_date or 'undated'})\n{p.text}")
        for p in passages
    ]
    retrieved = ""
    if quoted:
        retrieved = fit(
            "retrieved",
            "\n".join(delimit(text, source) for source, text in quoted),
            budget.retrieved,
            "\n".join(delimit(extractive_summary(text), source) for source, text in quoted),
            "\n".join(delimit(extractive_summary(text), source) for source, text in quoted[:2]),
            "Passages were found and did not fit. Escalate if the answer depends on them.",
        )
    # Tool output can quote a document, so it is wrapped like one.
    last = state.steps[-1] if state.steps else None
    observed = _observation(last)
    counts = (
        "; ".join(f"{r.tool}: {'ok' if r.ok else r.error_kind}" for r in last.results)
        if last
        else ""
    )
    observation = fit(
        "observation",
        delimit(observed, "tool-results"),
        budget.observation,
        delimit(counts[: budget.observation], "tool-results"),
    )
    user = "\n\n".join(
        part
        for part in (
            f"TASK\n{task}",
            f"POLICY\n{policy_text}",
            f"STATE\n{facts}",
            f"RECORD\n{protected}",
            f"RETRIEVED\n{retrieved}" if retrieved else "",
            f"LAST RESULT\n{observation}",
            prompt("order_agent_reminder").text,
        )
        if part
    )
    return Window(
        messages=[
            Message(role="system", content=system, cache_boundary=True),
            Message(role="user", content=user),
        ],
        tokens=tokens,
        compacted=compacted,
    )
