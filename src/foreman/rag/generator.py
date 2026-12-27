"""Answers that can be checked against what they cite.

The model writes, and code decides whether to believe it. Every statement needs a
citation, every citation must be a passage that was really retrieved, and every
figure must stand in the passage it points at. "Not in the documents" is an answer.

See ``docs/retrieval.md`` section 6.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict, Field

from foreman.agent.prompts import prompt
from foreman.models.knowledge import Passage
from foreman.models.tenancy import Principal
from foreman.providers.base import CallOptions, LLMProvider, Message, StepKind
from foreman.rag.retriever import Retriever, as_passage
from foreman.rag.tokens import identifiers, tokenise
from foreman.security.injection import delimit
from foreman.utils.text import citations_in, numbers_in

__all__ = ["Conflict", "Generator", "GroundedAnswer", "Statement", "check", "find_conflicts"]

ABSTAINED = "The documents do not answer this."


class Statement(BaseModel):
    model_config = ConfigDict(frozen=True)

    text: str
    citations: tuple[str, ...]
    #: Why it does not hold, or empty when it does.
    problem: str = ""


class Conflict(BaseModel):
    """Two versions of one document that say different things. Shown, never settled here."""

    model_config = ConfigDict(frozen=True)

    earlier: str
    earlier_date: str
    later: str
    later_date: str
    only_earlier: tuple[str, ...]
    only_later: tuple[str, ...]


class GroundedAnswer(BaseModel):
    question: str
    text: str
    abstained: bool = False
    statements: list[Statement] = Field(default_factory=list)
    conflicts: list[Conflict] = Field(default_factory=list)
    passages: list[Passage] = Field(default_factory=list)

    @property
    def unsupported(self) -> list[Statement]:
        return [s for s in self.statements if s.problem]

    @property
    def groundedness(self) -> float:
        if not self.statements:
            return 1.0
        return 1 - len(self.unsupported) / len(self.statements)


# A citation belongs to the sentence it follows, on either side of the full stop.
_ENDS = re.compile(r"(?<=[.!?])\s+(?!\[)|\n+|(?<=\])\s+(?=[A-Z])")


def check(text: str, passages: Sequence[Passage]) -> list[Statement]:
    """Each statement, with what is wrong with it."""
    known = {p.citation: p for p in passages}
    checked = []
    for part in _ENDS.split(text):
        sentence = part.strip(" \t-*")
        if not re.search(r"\w", sentence):
            continue
        cited = tuple(sorted(citations_in(sentence)))
        bare = sentence
        for citation in cited:
            bare = bare.replace(citation, " ")
        problem = ""
        if not cited:
            problem = "no citation"
        elif invented := [c for c in cited if c not in known]:
            problem = f"cites {', '.join(invented)}, which was not retrieved"
        else:
            sources = [known[c] for c in cited]
            shown = " ".join(
                f"{p.title} {p.heading} {p.text} {p.effective_date or ''}" for p in sources
            )
            missing = numbers_in(bare).keys() - numbers_in(shown).keys()
            if missing:
                problem = f"{', '.join(sorted(missing))} is not in the passage"
        checked.append(Statement(text=sentence, citations=cited, problem=problem))
    return checked


def _same_subject(one: Passage, two: Passage) -> bool:
    """Whether two clauses are about the same thing. A notice period is not a tolerance."""

    def words(text: str) -> set[str]:
        return {t for t in tokenise(text) if not t.isdigit()}

    if words(one.heading) & words(two.heading):
        return True
    a, b = words(one.text), words(two.text)
    return len(a & b) >= 0.4 * min(len(a), len(b))


def _terms(passage: Passage) -> set[str]:
    """The figures a clause sets, without the ones that only say which document it is."""
    naming = f"{passage.title} {passage.heading} {passage.effective_date or ''}"
    own = numbers_in(naming).keys() | {n.casefold() for n in numbers_in(naming)}
    return {
        n
        for n in numbers_in(passage.text)
        if n not in own and not identifiers(n) and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", n)
    }


def find_conflicts(passages: Sequence[Passage]) -> list[Conflict]:
    """Pairs where one document supersedes the other and their figures differ.

    Found by comparing, not by asking a model whether it noticed.
    """

    def document(passage: Passage) -> str:
        return passage.citation.strip("[]").partition("#")[0]

    conflicts = []
    for earlier in passages:
        for later in passages:
            if earlier.superseded_by is None or document(later) != earlier.superseded_by:
                continue
            if not _same_subject(earlier, later):
                continue
            a, b = _terms(earlier), _terms(later)
            if a - b and b - a:
                conflicts.append(
                    Conflict(
                        earlier=earlier.citation,
                        earlier_date=earlier.effective_date or "undated",
                        later=later.citation,
                        later_date=later.effective_date or "undated",
                        only_earlier=tuple(sorted(a - b)),
                        only_later=tuple(sorted(b - a)),
                    )
                )
    return conflicts


class Generator:
    def __init__(self, retriever: Retriever, model: LLMProvider, *, k: int = 6) -> None:
        self._retriever = retriever
        self._model = model
        self._k = k

    async def answer(
        self, principal: Principal, question: str, *, supplier_id: str | None = None
    ) -> GroundedAnswer:
        found = await self._retriever.search(
            principal, question, k=self._k, supplier_id=supplier_id
        )
        passages = [as_passage(f) for f in found]
        if not passages:
            # No evidence, so no model call. There is nothing for it to say.
            return GroundedAnswer(question=question, text=ABSTAINED, abstained=True)
        conflicts = find_conflicts(passages)
        messages = self._messages(question, passages)
        checked: list[Statement] = []
        for attempt in range(2):
            response = await self._model.complete(
                messages,
                options=CallOptions(
                    step=StepKind.ANSWER,
                    call_index=attempt,
                    prompt_version=prompt("answer").label,
                    feeds_write=False,
                    failed_validations=attempt,
                    question=question,
                    tenant_id=principal.tenant_id,
                ),
            )
            text = response.content.strip()
            if text.upper().startswith("NOT FOUND"):
                return GroundedAnswer(
                    question=question, text=ABSTAINED, abstained=True, passages=passages
                )
            checked = check(text, passages)
            problems = [f"- {s.text}: {s.problem}" for s in checked if s.problem]
            if checked and not problems:
                return GroundedAnswer(
                    question=question,
                    text=text,
                    statements=checked,
                    conflicts=conflicts,
                    passages=passages,
                )
            messages += [
                Message(role="assistant", content=text),
                Message(
                    role="user",
                    content="These statements do not hold. Correct or remove them:\n"
                    + "\n".join(problems or ["- the answer was empty"]),
                ),
            ]
        # What held is worth having. What did not is reported and never shown as fact.
        held = " ".join(s.text for s in checked if not s.problem)
        return GroundedAnswer(
            question=question,
            text=held or ABSTAINED,
            abstained=not held,
            statements=checked,
            conflicts=conflicts,
            passages=passages,
        )

    @staticmethod
    def _messages(question: str, passages: Sequence[Passage]) -> list[Message]:
        shown = "\n\n".join(
            delimit(
                f"{p.citation} {p.title}, {p.heading or 'no heading'}, "
                f"{p.effective_date or 'undated'}"
                + (f", superseded by {p.superseded_by}" if p.superseded_by else "")
                + f"\n{p.text}",
                p.citation,
            )
            for p in passages
        )
        return [
            Message(role="system", content=prompt("answer").text, cache_boundary=True),
            Message(role="user", content=f"PASSAGES\n{shown}\n\nQUESTION\n{question}"),
        ]
