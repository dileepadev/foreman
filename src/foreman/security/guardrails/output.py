"""Checks on what a model wrote, before anyone reads it or acts on it.

See ``docs/security.md`` section 2.
"""

from __future__ import annotations

import re
from collections.abc import Collection

from pydantic import BaseModel, ConfigDict

from foreman.security.masking import contains_secret, mask_secrets
from foreman.security.privacy import detect_pii, redact

__all__ = ["CheckedText", "check_text"]

_RULE_ID = re.compile(r"\b[A-Z]+(?:_[A-Z]+)*_\d{3}\b")
#: A passage as the library names it, with or without its brackets: CTR-1002-A1#2.
_SOURCE = re.compile(r"\[?\b(?=[\w.-]*[A-Za-z])([\w.-]+#\d+)\b\]?")


class CheckedText(BaseModel):
    model_config = ConfigDict(frozen=True)

    text: str
    flags: tuple[str, ...] = ()


def check_text(
    text: str,
    *,
    rules_fired: Collection[str] | None = None,
    sources: Collection[str] | None = None,
) -> CheckedText:
    """Redact what must not leave, and catch a rule or a source that the model made up.

    A model that disagrees with the rules engine is a signal, not a second opinion. The
    wrong rule is struck out rather than passed to a reviewer as a reason. So is a passage
    that this run never found: a small model copied one from the example in its prompt.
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
    if sources is not None:
        known = {source.strip("[]") for source in sources}

        def keep(found: re.Match[str]) -> str:
            if found.group(1) in known:
                return found.group(0)
            flags.append("unknown_source")
            return "[source that was not found]"

        text = _SOURCE.sub(keep, text)
    return CheckedText(text=text, flags=tuple(dict.fromkeys(flags)))
