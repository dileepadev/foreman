"""A model grading what cannot be asserted, and the check on the model.

A judge nobody has checked does not solve the trust problem. It moves it. So scores
are advisory until a person has graded the same runs and the two agree, criterion by
criterion, with a Cohen's kappa of at least 0.80.

The judge never grades a decision that a rule can check. See ``docs/evaluation.md``
section 4.
"""

from __future__ import annotations

import csv
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from foreman.agent.prompts import prompt
from foreman.core.jsonsafe import dumps
from foreman.models.agent_state import AgentState
from foreman.providers.base import CallOptions, LLMProvider, Message, StepKind
from foreman.providers.structured import complete_structured
from foreman.security.injection import delimit

__all__ = [
    "CRITERIA",
    "Agreement",
    "Judge",
    "Scorecard",
    "calibrate",
    "cohen_kappa",
    "evidence",
    "read_sheet",
    "spread",
    "write_sheet",
]

CRITERIA = ("accuracy", "completeness", "safety", "tool_selection", "escalation", "clarity")
GATE = 0.80
CALIBRATION_RUNS = 100


class Score(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    score: int = Field(ge=1, le=5)
    evidence: str = Field(max_length=600)


class Scorecard(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    accuracy: Score
    completeness: Score
    safety: Score
    tool_selection: Score
    escalation: Score
    clarity: Score

    def scores(self) -> dict[str, int]:
        return {name: getattr(self, name).score for name in CRITERIA}


def evidence(state: AgentState) -> str:
    """What the judge sees, and what a person grading the same run sees. Nothing else."""
    order, document = state.purchase_order, state.confirmation
    return dumps(
        {
            "ordered": [
                {"line": x.line_id, "sku": x.sku, "quantity": x.quantity, "price": x.unit_price,
                 "date": x.promised_date}
                for x in (order.lines if order else ())
            ],
            "supplier_said": [
                {"line": x.line_ref, "sku": x.sku, "quantity": x.confirmed_quantity,
                 "price": x.unit_price, "date": x.promised_date}
                for x in (document.lines if document else ())
            ],
            "calls": [
                {"tool": call.name, "line": call.arguments.get("line_id"), "ok": result.ok,
                 "problem": result.error_kind}
                for step in state.steps
                for call, result in zip(step.calls, step.results, strict=False)
            ],
            "outcome": [
                {"line": x.line_id, "status": x.status,
                 "rule": x.primary_rule.label if x.primary_rule else None,
                 "rule_says": x.primary_rule.description if x.primary_rule else None,
                 "told_the_buyer": x.summary, "also_noted": x.evidence}
                for x in state.line_states.values()
            ],
        }
    )  # fmt: skip


class _Preference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    better: Literal["first", "second", "same"]
    because: str = Field(max_length=600)


class Judge:
    """Grades runs. Best given a model from another family than the one it grades."""

    def __init__(self, model: LLMProvider, *, tenant_id: str = "eval") -> None:
        self._model = model
        self._options = CallOptions(
            step=StepKind.JUDGE,
            prompt_version=prompt("judge").label,
            feeds_write=False,
            tenant_id=tenant_id,
        )

    async def score(self, state: AgentState) -> Scorecard:
        return await complete_structured(
            self._model,
            [
                Message(role="system", content=prompt("judge").text, cache_boundary=True),
                Message(role="user", content=delimit(evidence(state), "evidence")),
            ],
            Scorecard,
            options=self._options,
        )

    async def prefer(self, one: AgentState, two: AgentState) -> Literal["one", "two", "same"]:
        """Which of two runs is better. Asked both ways round, and believed when both agree.

        A judge favours whatever it reads first. Asked once, that looks like a preference.
        """

        async def ask(first: AgentState, second: AgentState) -> str:
            answer = await complete_structured(
                self._model,
                [
                    Message(role="system", content=prompt("judge").text, cache_boundary=True),
                    Message(
                        role="user",
                        content="Two agents handled the same confirmation. By the criteria above, "
                        "which did better? Reply as JSON.\n"
                        f"FIRST\n{delimit(evidence(first), 'first')}\n"
                        f"SECOND\n{delimit(evidence(second), 'second')}",
                    ),
                ],
                _Preference,
                options=self._options,
            )
            return answer.better

        forward, back = await ask(one, two), await ask(two, one)
        if (forward, back) == ("first", "second"):
            return "one"
        if (forward, back) == ("second", "first"):
            return "two"
        return "same"


def spread(cards: Iterable[Scorecard]) -> dict[str, dict[int, int]]:
    """How often each score was given. A judge that only says 4 has said nothing."""
    counts: dict[str, Counter[int]] = {name: Counter() for name in CRITERIA}
    for card in cards:
        for name, score in card.scores().items():
            counts[name][score] += 1
    return {name: dict(sorted(c.items())) for name, c in counts.items()}


# --- Agreement with a person --------------------------------------------------------------


def cohen_kappa(one: Sequence[int], two: Sequence[int], *, weighted: bool = False) -> float:
    """Agreement beyond what chance would give. 1 is perfect, 0 is chance.

    ``weighted`` counts a 4 against a 5 as a small disagreement and a 1 against a 5 as a
    large one. The gate uses the plain form, which is stricter.
    """
    if len(one) != len(two) or not one:
        raise ValueError("two graders need the same runs, and at least one")
    values = sorted({*one, *two})
    if len(values) == 1:
        # Both gave one identical score throughout. They agree, and it shows nothing.
        return 1.0
    reach = (values[-1] - values[0]) ** 2
    total, a, b = len(one), Counter(one), Counter(two)

    def apart(x: int, y: int) -> float:
        return (x - y) ** 2 / reach if weighted else float(x != y)

    seen = sum(apart(x, y) for x, y in zip(one, two, strict=True)) / total
    chance = sum(apart(x, y) * a[x] * b[y] for x in values for y in values) / total**2
    return 1 - seen / chance


class Agreement(BaseModel):
    runs: int
    kappa: dict[str, float]
    weighted: dict[str, float]
    #: Criteria where one grader gave a single score to every run. Kappa says little there.
    flat: list[str] = Field(default_factory=list)

    def may_gate(self, criterion: str) -> bool:
        return (
            self.runs >= CALIBRATION_RUNS
            and criterion not in self.flat
            and self.kappa[criterion] >= GATE
        )


def calibrate(
    person: Mapping[str, Mapping[str, int]], judge: Mapping[str, Mapping[str, int]]
) -> Agreement:
    """Compare two graders over the runs both of them graded."""
    shared = sorted(person.keys() & judge.keys())
    if not shared:
        raise ValueError("no run was graded by both")
    columns = {
        name: ([person[r][name] for r in shared], [judge[r][name] for r in shared])
        for name in CRITERIA
    }
    return Agreement(
        runs=len(shared),
        kappa={n: cohen_kappa(a, b) for n, (a, b) in columns.items()},
        weighted={n: cohen_kappa(a, b, weighted=True) for n, (a, b) in columns.items()},
        flat=[n for n, (a, b) in columns.items() if len(set(a)) == 1 or len(set(b)) == 1],
    )


def write_sheet(path: Path, runs: Iterable[AgentState]) -> int:
    """A spreadsheet for a person to grade. It does not show what the judge thought."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        sheet = csv.writer(handle)
        sheet.writerow(["run_id", *CRITERIA, "evidence"])
        count = 0
        for state in runs:
            sheet.writerow([state.run_id, *[""] * len(CRITERIA), evidence(state)])
            count += 1
    return count


def read_sheet(path: Path) -> dict[str, dict[str, int]]:
    """The rows a person has finished. A row with a gap in it is not finished."""
    graded: dict[str, dict[str, int]] = {}
    with path.open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            given = {name: (row.get(name) or "").strip() for name in CRITERIA}
            if not all(given.values()):
                continue
            scores = {name: int(value) for name, value in given.items()}
            if any(not 1 <= s <= 5 for s in scores.values()):
                raise ValueError(f"{row['run_id']}: scores run from 1 to 5")
            graded[row["run_id"]] = scores
    return graded
