"""Making text smaller without changing what it says.

Cheapest first: drop fields nothing needs, count things that repeat, keep the
sentences that carry figures. Writing a new summary comes last, because a model can
change a number, so its output is checked and thrown away when one is missing.

See ``docs/memory.md`` section 6.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Iterable, Sequence
from decimal import Decimal

from foreman.providers.base import estimate_tokens
from foreman.utils.text import citations_in, numbers_in

__all__ = [
    "extractive_summary",
    "preserves_facts",
    "statistical_summary",
    "summarise_checked",
]

_SENTENCE = re.compile(r"(?<=[.!?;])\s+(?=[A-Z\[(\d])|\n+")


def preserves_facts(original: str, summary: str) -> bool:
    """True when every figure and citation survived, and none was invented."""
    return numbers_in(original).keys() == numbers_in(summary).keys() and citations_in(
        original
    ) == citations_in(summary)


def extractive_summary(text: str, *, keep: Iterable[str] = ()) -> str:
    """Drop sentences that carry no figure, no citation and no term in ``keep``."""
    terms = [t.casefold() for t in keep if t]
    kept = [
        sentence.strip()
        for sentence in _SENTENCE.split(text)
        if sentence.strip()
        and (
            numbers_in(sentence)
            or citations_in(sentence)
            or any(t in sentence.casefold() for t in terms)
        )
    ]
    return "\n".join(kept)


def statistical_summary(label: str, values: Sequence[Decimal]) -> str:
    """Count, range and outliers for many similar items, in place of the items."""
    if not values:
        return f"{label}: none"
    ordered = sorted(values)
    total, count = sum(ordered, Decimal(0)), len(ordered)
    median = ordered[count // 2]
    outliers = [v for v in ordered if median and abs(v - median) > 3 * abs(median)]
    text = f"{label}: {count}, from {ordered[0]} to {ordered[-1]}, total {total}"
    return f"{text}, unusual: {', '.join(map(str, outliers))}" if outliers else text


async def summarise_checked(
    text: str, *, budget: int, summarise: Callable[[str], Awaitable[str]]
) -> str:
    """Fit ``text`` in ``budget`` tokens, asking a model only when nothing else works.

    A summary that lost or invented a figure is discarded, however good it reads,
    and the extract is used instead.
    """
    if estimate_tokens(text) <= budget:
        return text
    extract = extractive_summary(text)
    if extract and estimate_tokens(extract) <= budget:
        return extract
    written = await summarise(extract or text)
    if preserves_facts(extract or text, written) and estimate_tokens(written) <= budget:
        return written
    return extract or text
