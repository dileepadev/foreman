"""Decision tables: the contract between the process expert and the code.

A table is TOML that a procurement lead can read. A condition is an expression
over named fields, compiled through a small whitelist. ``eval`` never sees it, so
a table can compare numbers and do nothing else.

See ``docs/process-decomposition.md`` section 3.
"""

from __future__ import annotations

import ast
import operator
import tomllib
from collections.abc import Callable, Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from foreman.models.decisions import Outcome

__all__ = ["CompiledRule", "DecisionTable", "PolicyDocument", "TableError", "load_policy"]

Value = Decimal | int | bool | str
Facts = Mapping[str, Value]

_COMPARE: dict[type[ast.cmpop], Callable[[Any, Any], bool]] = {
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
}


class TableError(ValueError):
    """A table that cannot be trusted. Raised when loading, never when deciding."""


class CompiledRule(BaseModel):
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    rule_id: str
    version: int
    owner: str
    description: str
    condition: str
    outcome: Outcome
    follow_up: str | None = None
    predicate: Callable[[Facts], bool] = Field(exclude=True, repr=False)


class DecisionTable(BaseModel):
    """Rules over a declared set of inputs. ``precedence`` breaks ties of severity."""

    model_config = ConfigDict(frozen=True)

    name: str
    question: str
    precedence: int
    inputs: tuple[str, ...]
    rules: tuple[CompiledRule, ...]


class PolicyDocument(BaseModel):
    """Every table in force at one policy version."""

    model_config = ConfigDict(frozen=True)

    version: int
    effective_from: str
    summary: str
    tables: tuple[DecisionTable, ...]

    def table(self, name: str) -> DecisionTable:
        for table in self.tables:
            if table.name == name:
                return table
        raise KeyError(name)


def _compile(node: ast.expr, inputs: frozenset[str], text: str) -> Callable[[Facts], Any]:
    """Turn a whitelisted syntax tree into a function. Anything else is refused."""
    match node:
        case ast.Constant(value=bool() as flag):
            return lambda _: flag
        case ast.Constant(value=int() as number):
            return lambda _: Decimal(number)
        case ast.Constant(value=float()):
            # The source text is the exact decimal the author typed.
            exact = Decimal(ast.get_source_segment(text, node) or "0")
            return lambda _: exact
        case ast.Name(id=name):
            if name not in inputs:
                raise TableError(f"{text!r} uses {name!r}, which is not a declared input")
            return lambda facts: facts[name]
        case ast.UnaryOp(op=ast.USub(), operand=operand):
            inner = _compile(operand, inputs, text)
            return lambda facts: -inner(facts)
        case ast.UnaryOp(op=ast.Not(), operand=operand):
            inner = _compile(operand, inputs, text)
            return lambda facts: not inner(facts)
        case ast.Call(func=ast.Name(id="abs"), args=[argument], keywords=[]):
            inner = _compile(argument, inputs, text)
            return lambda facts: abs(inner(facts))
        case ast.BoolOp(op=op, values=values):
            parts = [_compile(value, inputs, text) for value in values]
            combine = all if isinstance(op, ast.And) else any
            return lambda facts: combine(part(facts) for part in parts)
        case ast.Compare(left=left, ops=ops, comparators=comparators) if all(
            type(op) in _COMPARE for op in ops
        ):
            terms = [_compile(term, inputs, text) for term in (left, *comparators)]
            checks = [_COMPARE[type(op)] for op in ops]

            def compare(facts: Facts) -> bool:
                values = [term(facts) for term in terms]
                return all(
                    check(a, b) for check, a, b in zip(checks, values, values[1:], strict=False)
                )

            return compare
        case _:
            raise TableError(f"{text!r} contains {type(node).__name__}, which tables may not use")


def compile_condition(text: str, inputs: frozenset[str]) -> Callable[[Facts], bool]:
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as exc:
        raise TableError(f"{text!r} is not a valid condition") from exc
    predicate = _compile(tree.body, inputs, text)
    return lambda facts: bool(predicate(facts))


def _build_table(name: str, raw: Mapping[str, Any]) -> DecisionTable:
    inputs = tuple(raw["inputs"])
    known = frozenset(inputs)
    rules = tuple(
        CompiledRule(
            rule_id=row["id"],
            version=row["version"],
            owner=row["owner"],
            description=row["description"],
            condition=row["when"],
            outcome=Outcome(row["outcome"]),
            follow_up=row.get("follow_up"),
            predicate=compile_condition(row["when"], known),
        )
        for row in raw["rules"]
    )
    if not rules:
        raise TableError(f"{name}: a table needs at least one rule")
    return DecisionTable(
        name=name,
        question=raw["question"],
        precedence=raw["precedence"],
        inputs=inputs,
        rules=rules,
    )


def load_policy(source: Path | str) -> PolicyDocument:
    """Load and validate a policy document. Every problem surfaces here, at startup."""
    text = source.read_text(encoding="utf-8") if isinstance(source, Path) else source
    try:
        raw = tomllib.loads(text)
        tables = tuple(_build_table(name, body) for name, body in raw["tables"].items())
        document = PolicyDocument(
            version=raw["policy_version"],
            effective_from=str(raw["effective_from"]),
            summary=raw["summary"],
            tables=tables,
        )
    except TableError:
        raise
    except (KeyError, TypeError, ValueError) as exc:
        raise TableError(f"malformed policy document: {exc!r}") from exc

    ids = [rule.rule_id for table in document.tables for rule in table.rules]
    duplicates = {rule_id for rule_id in ids if ids.count(rule_id) > 1}
    if duplicates:
        raise TableError(f"rule IDs must be unique: {sorted(duplicates)}")
    ranks = [table.precedence for table in document.tables]
    if len(ranks) != len(set(ranks)):
        raise TableError("every table needs its own precedence")
    return document
