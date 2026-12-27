"""A person accepts or rejects a mapping field by field, and the answer is kept.

The mapper proposes, a person disposes, the system remembers. Accepted mappings are
versioned and never edited, so a record can always be traced to the mapping that
read it.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from foreman.core.errors import PermanentError, PolicyViolation
from foreman.mapping.schema_mapper import TRANSFORMS, FieldMapping, MappingProposal
from foreman.models.tenancy import Principal
from foreman.utils.clock import Clock, SystemClock
from foreman.utils.sqlite import Database

__all__ = [
    "AcceptedMapping",
    "FieldVerdict",
    "IncompleteReview",
    "MappingStore",
    "accept",
    "render_mapping",
]


class IncompleteReview(ValueError):  # noqa: N818
    """Fields that need a person have not been answered."""


class FieldVerdict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    target_field: str
    verdict: Literal["accept", "reject"]
    #: Take one of the runners-up instead of the first suggestion.
    use_source: str | None = None
    note: str = ""


class AcceptedMapping(BaseModel):
    model_config = ConfigDict(frozen=True)

    system: str
    target: str
    version: int = 0
    fields: tuple[FieldMapping, ...]
    accepted_by: str
    accepted_at: datetime

    def apply(self, record: Mapping[str, Any]) -> dict[str, Any]:
        """Our field names and types. Validate the result against the target model."""
        out: dict[str, Any] = {}
        for field in self.fields:
            value = record.get(field.source_field)
            if value is not None:
                try:
                    value = TRANSFORMS[field.transform](value) if field.transform else value
                except (ValueError, KeyError, ArithmeticError) as exc:
                    raise PermanentError(
                        f"{self.system}.{field.source_field} does not fit mapping "
                        f"v{self.version}: {field.transform} refused the value"
                    ) from exc
            out[field.target_field] = value
        return out


def render_mapping(proposal: MappingProposal) -> str:
    """What the reviewer reads: the fields that need them first, each with its evidence."""
    ordered = sorted(proposal.mappings, key=lambda m: (not m.requires_review, -m.weight))
    rows = [f"{proposal.system} -> {proposal.target}", ""]
    for m in ordered:
        mark = "REVIEW" if m.requires_review else "ok    "
        rows.append(
            f"{mark}  {m.source_field} -> {m.target_field}"
            f"  confidence {m.confidence:.2f}  weight {m.weight:.2f}"
        )
        rows += [f"          {e}" for e in m.evidence]
        rows += [
            f"          or {a.source_field} at {a.confidence:.2f}"
            for a in proposal.alternatives.get(m.target_field, ())
        ]
    if proposal.unmapped:
        rows += ["", f"No match for: {', '.join(proposal.unmapped)}"]
    if proposal.unused:
        rows.append(f"Not used: {', '.join(proposal.unused)}")
    return "\n".join(rows)


def accept(
    proposal: MappingProposal,
    verdicts: Iterable[FieldVerdict],
    *,
    reviewer: Principal,
    at: datetime | None = None,
) -> AcceptedMapping:
    """Turn a proposal and a person's answers into a mapping that may be used."""
    if reviewer.kind != "user":
        raise PolicyViolation(
            "only a person may accept a mapping", rule="HUMAN_ONLY", principal=reviewer.principal_id
        )
    answers = {v.target_field: v for v in verdicts}
    unknown = answers.keys() - {m.target_field for m in proposal.mappings}
    if unknown:
        raise ValueError(f"no such field in this proposal: {', '.join(sorted(unknown))}")
    waiting = [
        m.target_field
        for m in proposal.mappings
        if m.requires_review and m.target_field not in answers
    ]
    if waiting:
        raise IncompleteReview(f"still to be answered: {', '.join(waiting)}")

    kept: list[FieldMapping] = []
    for mapping in proposal.mappings:
        answer = answers.get(mapping.target_field)
        if answer and answer.verdict == "reject":
            continue
        if answer and answer.use_source and answer.use_source != mapping.source_field:
            options = proposal.alternatives.get(mapping.target_field, ())
            other = next((o for o in options if o.source_field == answer.use_source), None)
            if other is None:
                raise ValueError(
                    f"{answer.use_source} was not suggested for {mapping.target_field}"
                )
            mapping = other
        kept.append(mapping)
    sources = [m.source_field for m in kept]
    if len(set(sources)) != len(sources):
        raise ValueError("one source field cannot fill two of ours")
    return AcceptedMapping(
        system=proposal.system,
        target=proposal.target,
        fields=tuple(kept),
        accepted_by=reviewer.principal_id,
        accepted_at=at or SystemClock().now(),
    )


class MappingStore:
    """Accepted mappings by version. A new answer adds a version and changes none."""

    def __init__(self, db: Database | None = None, clock: Clock | None = None) -> None:
        self._db = db or Database()
        self._clock = clock or SystemClock()
        self._db.script(
            "CREATE TABLE IF NOT EXISTS mappings (system TEXT, target TEXT, version INTEGER,"
            " body TEXT NOT NULL, PRIMARY KEY (system, target, version))"
        )

    async def save(self, mapping: AcceptedMapping) -> AcceptedMapping:
        def work(db: sqlite3.Connection) -> AcceptedMapping:
            (latest,) = db.execute(
                "SELECT coalesce(max(version), 0) FROM mappings WHERE system = ? AND target = ?",
                (mapping.system, mapping.target),
            ).fetchone()
            saved = mapping.model_copy(update={"version": latest + 1})
            db.execute(
                "INSERT INTO mappings VALUES (?, ?, ?, ?)",
                (saved.system, saved.target, saved.version, saved.model_dump_json()),
            )
            return saved

        return await self._db.awrite(work)

    async def get(
        self, system: str, target: str, version: int | None = None
    ) -> AcceptedMapping | None:
        """The latest version, or the one that read an old record."""
        rows = await self._db.aquery(
            "SELECT body FROM mappings WHERE system = ? AND target = ?"
            " AND (? IS NULL OR version = ?) ORDER BY version DESC LIMIT 1",
            (system, target, version, version),
        )
        return AcceptedMapping.model_validate_json(rows[0][0]) if rows else None
