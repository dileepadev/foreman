"""JSON schemas, in the dialects vendors accept.

Pydantic writes more than any of them reads. Whatever is left out here is still enforced,
because every answer is validated by the same Pydantic model when it comes back.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

__all__ = ["inlined", "strict"]

#: Constraints that schema-constrained decoding does not support everywhere.
_LEFT_OUT = frozenset(
    {
        "default",
        "examples",
        "exclusiveMaximum",
        "exclusiveMinimum",
        "format",
        "maxItems",
        "maxLength",
        "maximum",
        "minItems",
        "minLength",
        "minimum",
        "multipleOf",
        "pattern",
        "title",
        "uniqueItems",
    }
)


def inlined(schema: dict[str, Any]) -> dict[str, Any]:
    """The same schema with every ``$ref`` replaced by what it points to."""
    definitions = schema.get("$defs", {})

    def walk(node: Any, inside: tuple[str, ...]) -> Any:
        if isinstance(node, list):
            return [walk(item, inside) for item in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            name = str(node["$ref"]).rsplit("/", 1)[-1]
            if name in inside:
                raise ValueError(f"{name} contains itself, and cannot be written out in full")
            extra = {k: v for k, v in node.items() if k != "$ref"}
            return walk(definitions[name] | extra, (*inside, name))
        return {key: walk(value, inside) for key, value in node.items() if key != "$defs"}

    return dict(walk(schema, ()))


def strict(model: type[BaseModel]) -> dict[str, Any]:
    """For constrained decoding: every field is required, and there are no others.

    A field that may be absent has to accept null instead, so the model has to say that it
    found nothing. A field with a default would let it say nothing at all.
    """

    def walk(node: Any, *, names: bool = False) -> Any:
        if isinstance(node, list):
            return [walk(item) for item in node]
        if not isinstance(node, dict):
            return node
        if names:  # The keys are field names here, and a field may be called "title".
            return {key: walk(value) for key, value in node.items()}
        kept = {
            key: walk(value, names=key == "properties")
            for key, value in node.items()
            if key not in _LEFT_OUT
        }
        if kept.get("type") == "object":
            fields = kept.setdefault("properties", {})
            kept["required"] = list(fields)
            kept["additionalProperties"] = False
        return kept

    return dict(walk(inlined(model.model_json_schema())))
