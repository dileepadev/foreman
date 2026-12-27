"""Proposes how one system's fields correspond to ours. It never applies a guess.

A wrong mapping is wrong for every record that follows, so each candidate carries
two scores. Confidence says how sure we are. Weight says how much a mistake costs.
Either one alone can send a field to a person.

See ``docs/integration.md`` section 5.
"""

from __future__ import annotations

import re
import types
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Union, get_args, get_origin

from pydantic import BaseModel, ConfigDict, Field, computed_field

__all__ = ["TRANSFORMS", "FieldMapping", "MappingProposal", "propose"]

CONFIDENT = 0.85
HEAVY = 0.7
#: Without a record known to both sides, a name and a type are only a suggestion.
WITHOUT_VALUES = 0.8


class FieldMapping(BaseModel):
    model_config = ConfigDict(frozen=True)

    source_field: str
    target_field: str
    #: How likely this pairing is correct.
    confidence: float = Field(ge=0, le=1)
    #: How much a mistake here costs.
    weight: float = Field(ge=0, le=1)
    evidence: tuple[str, ...] = ()
    transform: str | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def requires_review(self) -> bool:
        return self.confidence < CONFIDENT or self.weight >= HEAVY


class MappingProposal(BaseModel):
    model_config = ConfigDict(frozen=True)

    system: str
    target: str
    mappings: tuple[FieldMapping, ...]
    #: Runners-up, by target field, so a reviewer who rejects one has somewhere to go.
    alternatives: dict[str, tuple[FieldMapping, ...]] = Field(default_factory=dict)
    #: Fields of ours that nothing matched, with the required ones first.
    unmapped: tuple[str, ...] = ()
    unused: tuple[str, ...] = ()


# --- Transforms ------------------------------------------------------------------


def _localised(value: Any) -> Decimal:
    return Decimal(str(value).replace(".", "").replace(",", "."))


def _day_first(value: Any) -> date:
    return datetime.strptime(str(value)[:10], "%d/%m/%Y").date()


#: Every way a value may be changed on its way in. A mapping names one of these or none.
TRANSFORMS: dict[str, Callable[[Any], Any]] = {
    "string_to_decimal": lambda v: Decimal(str(v)),
    "localised_to_decimal": _localised,
    "minor_units_to_decimal": lambda v: Decimal(str(v)) / 100,
    "string_to_int": lambda v: int(str(v)),
    "compact_to_date": lambda v: datetime.strptime(str(v), "%Y%m%d").date(),
    "day_first_to_date": _day_first,
    "timestamp_to_date": lambda v: datetime.fromisoformat(str(v)).date(),
    "string_to_date": lambda v: date.fromisoformat(str(v)),
    "yes_no_to_bool": lambda v: {"Y": True, "N": False}[str(v)],
}

_FOR_KIND: dict[str, tuple[str, ...]] = {
    "money": ("string_to_decimal", "minor_units_to_decimal", "localised_to_decimal"),
    "integer": ("string_to_int",),
    "date": ("compact_to_date", "string_to_date", "timestamp_to_date", "day_first_to_date"),
    "flag": ("yes_no_to_bool",),
}


# --- Evidence ----------------------------------------------------------------------

#: Words that mean the same thing in different systems.
_SAME = {
    "qty": "quantity", "vendor": "supplier", "material": "sku", "part": "sku", "item": "sku",
    "no": "id", "number": "id", "ref": "id", "num": "id", "key": "id", "delivery": "promised",
    "eta": "promised", "due": "promised", "amount": "price", "cost": "price", "text": "description",
    "desc": "description", "name": "description", "curr": "currency", "order": "po", "doc": "po",
    "purchase": "po", "state": "status", "short": "", "code": "", "current": "",
}  # fmt: skip

_WEIGHTS = (
    (("price", "quantity", "currency", "total"), 1.0),
    (("id", "sku", "contract"), 0.9),
    (("date", "promised", "status"), 0.8),
    (("description", "note", "comment"), 0.2),
)


def _words(name: str) -> set[str]:
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])|[_\-.\s]+", " ", name)
    words = {_SAME.get(w, w) for w in spaced.casefold().split()}
    return words - {""}


def weight_of(target_field: str) -> float:
    words = _words(target_field)
    return max((w for names, w in _WEIGHTS if words & set(names)), default=0.5)


def _kind(annotation: Any) -> str:
    """What a field of ours holds, in the few categories a mapping cares about."""
    origin = get_origin(annotation)
    if origin is Annotated:
        return _kind(get_args(annotation)[0])
    if origin in (Union, types.UnionType):
        return _kind(next(a for a in get_args(annotation) if a is not type(None)))
    if not isinstance(annotation, type):
        return "other"
    for kind, base in (
        ("flag", bool),
        ("integer", int),
        ("money", Decimal),
        ("date", date),
        ("text", str),
    ):
        if issubclass(annotation, base):
            return kind
    return "other"


def _converted(transform: str | None, values: Sequence[Any]) -> list[Any] | None:
    """Every sample through a transform, or ``None`` when any one of them does not fit."""
    if transform is None:
        return list(values)
    try:
        return [TRANSFORMS[transform](v) for v in values]
    except (ValueError, KeyError, InvalidOperation):
        return None


def _ways(kind: str, samples: Sequence[Any]) -> list[str | None]:
    if not samples or any(isinstance(s, dict | list) for s in samples):
        return []
    if kind == "text":
        return [None] if all(isinstance(s, str) for s in samples) else []
    if kind == "integer" and all(type(s) is int for s in samples):
        return [None]
    if kind == "flag" and all(type(s) is bool for s in samples):
        return [None]
    return [t for t in _FOR_KIND.get(kind, ()) if _converted(t, samples) is not None]


def _name_score(source: str, target: str) -> float:
    a, b = _words(source), _words(target)
    return len(a & b) / len(a | b) if a | b else 0.0


def _candidate(
    source: str,
    target: str,
    kind: str,
    records: Sequence[Mapping[str, Any]],
    known: Sequence[Mapping[str, Any]],
) -> FieldMapping | None:
    samples = [r[source] for r in records if r.get(source) is not None]
    ways = _ways(kind, samples)
    if not ways:
        return None
    name = _name_score(source, target)
    evidence = [f"names agree {name:.0%}"] if name else []

    best, agreement = ways[0], None
    if known:
        pairs = [
            (r[source], k[target])
            for r, k in zip(records, known, strict=True)
            if r.get(source) is not None and k.get(target) is not None
        ]
        for way in ways:
            values = _converted(way, [p[0] for p in pairs]) or []
            hits = sum(v == p[1] for v, p in zip(values, pairs, strict=False))
            share = hits / len(pairs) if pairs else 0.0
            if agreement is None or share > agreement:
                best, agreement = way, share
        evidence.append(f"values agree on {agreement or 0:.0%} of {len(pairs)} known records")
    elif len(ways) > 1:
        evidence.append(f"could also be {', '.join(str(w) for w in ways[1:])}")

    if best:
        shown = _converted(best, samples[:1]) or [None]
        evidence.append(f"{best}: {samples[0]!r} becomes {shown[0]}")
    if agreement is None:
        score = WITHOUT_VALUES * name - (0.15 if len(ways) > 1 else 0.0)
    else:
        score = 0.3 * name + 0.7 * agreement
        if len({str(s) for s in samples}) == 1 and len(samples) > 1:
            evidence.append("every sample is the same, so agreement proves little")
            score *= 0.8
    if best == "day_first_to_date" and all(int(str(s)[:2]) <= 12 for s in samples):
        evidence.append("day and month could be the other way round")
        score = min(score, 0.6)
    if score < 0.2:
        return None
    return FieldMapping(
        source_field=source,
        target_field=target,
        confidence=round(min(score, 1.0), 2),
        weight=weight_of(target),
        evidence=tuple(evidence),
        transform=best,
    )


def propose(
    system: str,
    records: Sequence[Mapping[str, Any]],
    target: type[BaseModel],
    *,
    known: Sequence[Mapping[str, Any]] = (),
) -> MappingProposal:
    """Suggest a source field for each field of ``target``.

    ``known`` holds the same records as we already have them, in the same order. It is
    the only evidence that can tell a price in pence from a price in pounds.
    """
    if known and len(known) != len(records):
        raise ValueError("known records must line up with the source records")
    sources = sorted({name for record in records for name in record})
    found: dict[str, list[FieldMapping]] = {}
    for field, info in target.model_fields.items():
        kind = _kind(info.annotation)
        options = [_candidate(s, field, kind, records, known) for s in sources]
        found[field] = sorted(
            (o for o in options if o), key=lambda o: (-o.confidence, o.source_field)
        )

    # Strongest pairs first, and each source field is used once.
    chosen: dict[str, FieldMapping] = {}
    used: set[str] = set()
    for option in sorted(
        (o for options in found.values() for o in options),
        key=lambda o: (-o.confidence, o.target_field, o.source_field),
    ):
        if option.target_field in chosen or option.source_field in used:
            continue
        rival = next(
            (
                o
                for o in found[option.target_field]
                if o.source_field != option.source_field and o.source_field not in used
            ),
            None,
        )
        if rival and option.confidence - rival.confidence < 0.1:
            option = option.model_copy(
                update={
                    "confidence": min(option.confidence, 0.6),
                    "evidence": (*option.evidence, f"{rival.source_field} fits nearly as well"),
                }
            )
        chosen[option.target_field] = option
        used.add(option.source_field)

    missing = [f for f in target.model_fields if f not in chosen]
    missing.sort(key=lambda f: not target.model_fields[f].is_required())
    return MappingProposal(
        system=system,
        target=target.__name__,
        mappings=tuple(chosen[f] for f in target.model_fields if f in chosen),
        alternatives={
            f: rest
            for f, options in found.items()
            if (rest := tuple(o for o in options if o.source_field != _source(chosen, f))[:3])
        },
        unmapped=tuple(missing),
        unused=tuple(s for s in sources if s not in used),
    )


def _source(chosen: Mapping[str, FieldMapping], field: str) -> str | None:
    return chosen[field].source_field if field in chosen else None
