"""Identifiers, figures and citations inside text."""

from __future__ import annotations

import re
from collections import Counter

__all__ = ["citations_in", "mentions", "numbers_in"]

_NUMBER = re.compile(r"(?<![\w.])\d+(?:[.,/-]\d+)*%?(?![\w])")
# Identifiers such as PO-1001 or WDG-003-A. Their digits are part of the name.
_IDENTIFIER = re.compile(r"\b[A-Za-z]+(?:[-_][A-Za-z0-9]+)*[-_]?\d[\w-]*\b")
_CITATION = re.compile(r"\[[A-Za-z][\w-]*(?:#[\w-]+)?\]")


def mentions(text: str, identifier: str) -> bool:
    """A whole-identifier match, so ``SUP-11`` is not found inside ``SUP-114``."""
    return re.search(rf"(?<![\w-]){re.escape(identifier)}(?![\w-])", text) is not None


def numbers_in(text: str) -> Counter[str]:
    """Every figure and identifier, with how often it appears."""
    names = _IDENTIFIER.findall(text)
    rest = _IDENTIFIER.sub(" ", text)
    return Counter([*names, *_NUMBER.findall(rest)])


def citations_in(text: str) -> set[str]:
    return set(_CITATION.findall(text))
