"""Checks on what a model wrote, before anyone reads it or acts on it.

See ``docs/security.md`` section 2.
"""

from __future__ import annotations

import re
from collections.abc import Collection

from pydantic import BaseModel, ConfigDict

from foreman.security.masking import contains_secret, mask_secrets
from foreman.security.privacy import detect_pii, redact

__all__ = ["CheckedText", "check_citations", "check_text"]

_RULE_ID = re.compile(r"\b[A-Z]+(?:_[A-Z]+)*_\d{3}\b")
_CITATION = re.compile(r"\[([^\[\]\s]+)\]")


class CheckedText(BaseModel):
    model_config = ConfigDict(frozen=True)

    text: str
    flags: tuple[str, ...] = ()


def check_text(text: str, *, rules_fired: Collection[str] | None = None) -> CheckedText:
    """Redact what must not leave, and catch a model naming a rule that did not fire.

    A model that disagrees with the rules engine is a signal, not a second opinion.
    The wrong rule is struck out rather than passed to a reviewer as a reason.
    """
    flags: list[str] = []
    if contains_secret(text):
        flags.append("secret")
        text = mask_secrets(text)
    if detect_pii(text):
        flags.append("personal_data")
        text = redact(text)
    if rules_fired is not None:
        claimed = set(_RULE_ID.findall(text))
        for rule in sorted(claimed - set(rules_fired)):
            flags.append("contradicts_rules")
            text = text.replace(rule, "[rule that did not fire]")
    return CheckedText(text=text, flags=tuple(dict.fromkeys(flags)))


def check_citations(answer: str, known: Collection[str]) -> tuple[list[str], list[str]]:
    """``(valid, invented)`` citations. One invented source rejects the whole answer."""
    cited = list(dict.fromkeys(_CITATION.findall(answer)))
    return [c for c in cited if c in known], [c for c in cited if c not in known]
