"""Personal data: finding it, redacting it, expiring it, and erasing it everywhere.

Redaction happens as a trace is written. Redacting on read would leave the raw
data on disk, in backups and in every copy anyone made.

See ``docs/security.md`` section 8.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict

from foreman.security.masking import mask_secrets

__all__ = [
    "Erasable",
    "ErasureReport",
    "ErasureService",
    "KnownNames",
    "PiiMatch",
    "Redactor",
    "detect_pii",
    "redact",
]


class PiiMatch(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: str
    start: int
    end: int


_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
# A leading + or 0 and separators. Bare digit runs are order numbers here, not phones.
_PHONE = re.compile(r"(?<![\w.])(?:\+\d{1,3}[ .-]?|0)(?:\(?\d{2,5}\)?[ .-]?){2,4}\d{2,4}(?![\w.])")
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){3,7}(?: ?[A-Z0-9]{1,3})?\b")
_LABELLED = re.compile(
    r"\b(?i:contact|attn|attention|signed(?: by)?|account manager|prepared by|approved by)"
    r"\s*[:\-]\s*(?P<name>[A-Z][\w'\u2019-]+(?: +[A-Z][\w'\u2019.-]+){0,3})"
)


_WORD = re.compile(r"\w+")


def _same(word: str) -> str:
    """One spelling for every form that ``re.IGNORECASE`` treats as the same."""
    return word.casefold().replace("\u0307", "").replace("\u0131", "i")


class KnownNames:
    """Names to look for, found by their first word.

    A customer list has thousands of names and every line of a trace is checked, so trying
    each name on each text would cost more than the work being traced.
    """

    def __init__(self, names: Iterable[str] = ()) -> None:
        self._by_first: dict[str, dict[str, re.Pattern[str]]] = {}
        self.add(names)

    def add(self, names: Iterable[str]) -> None:
        for name in names:
            start = _WORD.search(name)
            if start is None:
                continue
            whole = name[start.start() :].strip()
            self._by_first.setdefault(_same(start.group()), {})[whole] = re.compile(
                rf"{re.escape(whole)}(?!\w)", re.IGNORECASE
            )

    def find(self, text: str) -> list[PiiMatch]:
        if not self._by_first:
            return []
        return [
            PiiMatch(kind="name", start=match.start(), end=match.end())
            for word in _WORD.finditer(text)
            for pattern in self._by_first.get(_same(word.group()), {}).values()
            if (match := pattern.match(text, word.start()))
        ]


def detect_pii(text: str, known_names: Iterable[str] | KnownNames = ()) -> list[PiiMatch]:
    """Emails, phone numbers, bank accounts, labelled names, and names we were told.

    A pattern cannot recognise an arbitrary name, so contacts already known from
    the CRM are passed in rather than guessed at.
    """
    found = [PiiMatch(kind="email", start=m.start(), end=m.end()) for m in _EMAIL.finditer(text)]
    found += [PiiMatch(kind="iban", start=m.start(), end=m.end()) for m in _IBAN.finditer(text)]
    found += [PiiMatch(kind="phone", start=m.start(), end=m.end()) for m in _PHONE.finditer(text)]
    found += [
        PiiMatch(kind="name", start=m.start("name"), end=m.end("name"))
        for m in _LABELLED.finditer(text)
    ]
    names = known_names if isinstance(known_names, KnownNames) else KnownNames(known_names)
    found += names.find(text)
    found.sort(key=lambda m: (m.start, -m.end))
    kept: list[PiiMatch] = []
    for match in found:
        if not kept or match.start >= kept[-1].end:
            kept.append(match)
    return kept


def redact(text: str, known_names: Iterable[str] | KnownNames = ()) -> str:
    """Replace personal data with its kind, so a reader still sees what was there."""
    for match in reversed(detect_pii(text, known_names)):
        text = f"{text[: match.start]}[{match.kind}]{text[match.end :]}"
    return text


class Redactor:
    """Masks secrets and personal data through a whole structure."""

    #: Fields that hold personal data whatever their value looks like.
    PERSONAL_FIELDS = frozenset(
        {"contact_name", "full_name", "email", "phone", "address", "signature", "primary_contact"}
    )

    def __init__(self, known_names: Iterable[str] = ()) -> None:
        self._names = KnownNames(known_names)

    def learn(self, names: Iterable[str]) -> None:
        self._names.add(names)

    def text(self, text: str) -> str:
        return redact(mask_secrets(text), self._names)

    def value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, Mapping):
            return {
                self.text(str(k)): f"[{k}]"
                if str(k).casefold() in self.PERSONAL_FIELDS and v
                else self.value(v)
                for k, v in value.items()
            }
        if isinstance(value, list | tuple | set | frozenset):
            return [self.value(v) for v in value]
        return value


class Erasable(Protocol):
    """A store that can forget an entity and prove that it did."""

    name: str

    async def erase_entity(self, tenant_id: str, entity_id: str) -> int: ...
    async def mentions_entity(self, tenant_id: str, entity_id: str) -> bool: ...
    async def expire(self, tenant_id: str, before: datetime) -> int: ...


@runtime_checkable
class RunLinked(Protocol):
    """A store that knows a run by its ID, and may never say whose order it was."""

    async def erase_runs(self, tenant_id: str, run_ids: Sequence[str]) -> int: ...
    async def holds_runs(self, tenant_id: str, run_ids: Sequence[str]) -> bool: ...


class RunFinder(Protocol):
    async def runs_mentioning(self, tenant_id: str, entity_id: str) -> list[str]: ...


class ErasureReport(BaseModel):
    tenant_id: str
    entity_id: str
    removed: dict[str, int]
    remaining: list[str]

    @property
    def complete(self) -> bool:
        return not self.remaining


class ErasureService:
    """Erases from every store, then looks again.

    Most systems find out at audit that erasure only covered the main database.
    This one asks each store afterwards, and reports any that still remember.

    A review of a supplier's order names the order and the run, and not the supplier.
    So the runs are looked up first, and what belongs to them goes too. The store that
    finds them comes last in the list: if erasing stops half way, it can start again.
    """

    def __init__(self, stores: Sequence[Erasable], runs: RunFinder | None = None) -> None:
        self._stores = tuple(stores)
        self._runs = runs

    @property
    def store_names(self) -> tuple[str, ...]:
        return tuple(store.name for store in self._stores)

    async def erase(self, tenant_id: str, entity_id: str) -> ErasureReport:
        runs = await self._runs.runs_mentioning(tenant_id, entity_id) if self._runs else []
        removed: dict[str, int] = {}
        for store in self._stores:
            removed[store.name] = await store.erase_entity(tenant_id, entity_id)
            if runs and isinstance(store, RunLinked):
                removed[store.name] += await store.erase_runs(tenant_id, runs)
        remaining = [
            s.name
            for s in self._stores
            if await s.mentions_entity(tenant_id, entity_id)
            or (runs and isinstance(s, RunLinked) and await s.holds_runs(tenant_id, runs))
        ]
        return ErasureReport(
            tenant_id=tenant_id, entity_id=entity_id, removed=removed, remaining=remaining
        )

    async def expire(self, tenant_id: str, before: datetime) -> dict[str, int]:
        return {s.name: await s.expire(tenant_id, before) for s in self._stores}
