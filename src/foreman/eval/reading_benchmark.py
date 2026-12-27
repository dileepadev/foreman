"""How well a model reads what suppliers write.

Ten documents with known answers, in the layouts that cause trouble. Each is read the way
a run reads it: the same prompt, the same schema and the same check of every figure
against the page. What matters most is not how often the model is wrong. It is whether a
wrong figure could pass for a sure one, because that is the one nobody would look at.

See ``docs/evaluation.md`` section 5.
"""

from __future__ import annotations

import tomllib
from collections.abc import Callable, Iterable, Sequence
from datetime import date
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from foreman.agent.prompts import prompt
from foreman.core.errors import ForemanError
from foreman.models.procurement import ConfirmedLine
from foreman.providers.base import CallOptions, LLMProvider, Message, StepKind
from foreman.providers.structured import complete_structured
from foreman.runtime.reconcile import verify_against_document
from foreman.runtime.steps import CRITIQUE_BELOW, READING_TOKENS, ExtractedConfirmation
from foreman.security.injection import delimit
from foreman.utils.clock import Clock, SystemClock

__all__ = [
    "TARGET",
    "Reading",
    "Sample",
    "accuracy",
    "load_samples",
    "read_samples",
    "render_readings",
]

#: The share of fields that should be right.
TARGET = 0.95
SAMPLES = Path(__file__).with_name("readings.toml")
#: At or above this, a line is acted on without a flag.
SURE = 0.9


class _Answer(BaseModel):
    """What one line of a document says."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ref: str | None = None
    sku: str
    quantity: int
    price: Decimal
    due: date | None = None
    rest: date | None = None
    doubtful: bool = False


class Sample(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    trap: str
    text: str
    line: tuple[_Answer, ...] = Field(min_length=1)


class Reading(BaseModel):
    """One document, as it was read."""

    name: str
    fields: int = 0
    right: int = 0
    #: What was wrong, for a person to read.
    wrong: list[str] = Field(default_factory=list)
    #: Wrong figures on lines that nobody would have been asked about.
    unnoticed: list[str] = Field(default_factory=list)
    #: The confidence of each line after the check, and whether all of it was right.
    lines: list[tuple[float, bool]] = Field(default_factory=list)
    seconds: float = 0.0


def load_samples(path: Path = SAMPLES) -> list[Sample]:
    found = tomllib.loads(path.read_text(encoding="utf-8"))["document"]
    return [Sample.model_validate(d) for d in found]


def _fields(answer: _Answer, line: ConfirmedLine) -> list[tuple[str, object, object]]:
    pairs: list[tuple[str, object, object]] = [
        ("part", answer.sku, line.sku),
        ("quantity", answer.quantity, line.confirmed_quantity),
        ("price", answer.price, line.unit_price),
        ("date", answer.due, line.promised_date),
        ("rest", answer.rest, line.remainder_date),
    ]
    # Lines are matched by part as well, so a reference is only judged where there is one.
    return [("line", answer.ref, line.line_ref), *pairs] if answer.ref else pairs


def _compare(sample: Sample, lines: Sequence[ConfirmedLine]) -> Reading:
    found = Reading(name=sample.name)
    left = list(lines)
    for answer in sample.line:
        line = next((x for x in left if x.sku == answer.sku), None)
        if line is None:
            found.fields += 5 + bool(answer.ref)
            found.wrong.append(f"{answer.sku} was not read")
            continue
        left.remove(line)
        pairs = _fields(answer, line)
        wrong = [f"{answer.sku} {n}: {got}, not {want}" for n, want, got in pairs if got != want]
        sure = line.extraction_confidence
        found.fields += len(pairs)
        found.right += len(pairs) - len(wrong)
        found.wrong += wrong
        found.lines.append((sure, not wrong and not answer.doubtful))
        if sure >= CRITIQUE_BELOW:
            found.unnoticed += wrong
            if answer.doubtful:
                found.unnoticed.append(f"{answer.sku} cannot be read, and was read as sure")
    for line in left:
        said = f"{line.sku or line.description or 'a line'} is not in the document"
        found.wrong.append(said)
        if line.extraction_confidence >= CRITIQUE_BELOW:
            found.unnoticed.append(said)
    return found


async def read_samples(
    model: LLMProvider,
    samples: Iterable[Sample] | None = None,
    *,
    clock: Clock | None = None,
    on_done: Callable[[Reading], None] = lambda _: None,
) -> list[Reading]:
    """Read each document once, one after another."""
    clock, readings = clock or SystemClock(), []
    used = prompt("extract")
    for sample in samples if samples is not None else load_samples():
        started = clock.monotonic()
        try:
            answer = await complete_structured(
                model,
                [
                    Message(role="system", content=used.text, cache_boundary=True),
                    Message(role="user", content=delimit(sample.text, f"sample://{sample.name}")),
                ],
                ExtractedConfirmation,
                options=CallOptions(
                    step=StepKind.EXTRACT,
                    prompt_version=used.label,
                    max_output_tokens=READING_TOKENS,
                    sensitive=True,
                    tenant_id="eval",
                    run_id="reading",
                ),
            )
        except ForemanError as exc:
            # Nothing came out, so every field is missing and nothing is believed.
            reading = _compare(sample, [])
            reading.wrong = [f"could not be read: {exc}"]
        else:
            reading = _compare(sample, verify_against_document(sample.text, answer.lines)[0])
        reading.seconds = clock.monotonic() - started
        readings.append(reading)
        on_done(reading)
    return readings


def accuracy(readings: Sequence[Reading]) -> float:
    return sum(r.right for r in readings) / max(1, sum(r.fields for r in readings))


def render_readings(readings: Sequence[Reading], model: str) -> str:
    share, unnoticed = accuracy(readings), [u for r in readings for u in r.unnoticed]
    out = [
        "# Reading supplier documents",
        "",
        f"`{model}` with `{prompt('extract').label}`: {share:.1%} of "
        f"{sum(r.fields for r in readings)} fields right, against a target of {TARGET:.0%}. "
        f"{len(unnoticed)} wrong or unreadable fields passed as sure.",
        "",
        "| Document | Fields right | Time |",
        "| --- | --- | --- |",
        *(f"| {r.name} | {r.right} of {r.fields} | {r.seconds:.0f}s |" for r in readings),
        "",
        "| Confidence after the check | Lines | All right |",
        "| --- | --- | --- |",
    ]
    lines = [line for r in readings for line in r.lines]
    for label, low, high in (
        (f"{SURE} and up: acted on", SURE, 1.01),
        (f"{CRITIQUE_BELOW} to {SURE}: acted on and flagged", CRITIQUE_BELOW, SURE),
        (f"under {CRITIQUE_BELOW}: goes to a person", 0.0, CRITIQUE_BELOW),
    ):
        inside = [right for sure, right in lines if low <= sure < high]
        good = f"{sum(inside) / len(inside):.0%}" if inside else "-"
        out.append(f"| {label} | {len(inside)} | {good} |")
    for reading in readings:
        if reading.wrong or reading.unnoticed:
            out += ["", f"## {reading.name}", ""]
            out += [f"- {w}" for w in reading.wrong]
            out += [f"- **Passed as sure:** {u}" for u in reading.unnoticed]
    return "\n".join(out)
