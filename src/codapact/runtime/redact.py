"""Find and mask values of ``format: password`` types, for request traces (``--verbose``).

Masking happens on the arguments, before a request is encoded: the traced URL is built
from a copy whose secret strings are replaced with ``***``, so no encoding of a secret
(URL, JSON in a query value, ``deepObject`` keys) can slip past a text search.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from codapact.model.api import Api, Operation
from codapact.model.types import (
    Alias,
    ListOf,
    MapOf,
    Nullable,
    Primitive,
    Record,
    Ref,
    TypeDef,
    TypeExpr,
    Union,
)

MASK = "***"


def _definition(api: Api, name: str) -> TypeDef | None:
    return next((d for d in api.types if d.name == name), None)


def _children(api: Api, node: TypeExpr | TypeDef) -> list[TypeExpr]:
    """Types nested directly in ``node`` (aliases and references resolved by the caller)."""
    match node:
        case Nullable(inner=inner) | ListOf(item=inner) | MapOf(value=inner):
            return [inner]
        case Alias(target=target):
            return [target]
        case Record():
            extra = [node.additional] if node.additional is not None else []
            return [f.type for f in node.fields] + extra
        case Union():
            return [v.type for v in node.variants]
        case Ref(name=name):
            definition = _definition(api, name)
            return [] if definition is None else [*_children(api, definition)]
        case _:
            return []


def _is_secret(node: TypeExpr | TypeDef) -> bool:
    return isinstance(node, Primitive) and node.format == "password"


def has_secret(api: Api, expr: TypeExpr) -> bool:
    """Whether a ``format: password`` string can appear anywhere in a value of ``expr``."""
    seen: set[str] = set()
    pending: list[TypeExpr] = [expr]
    while pending:
        node = pending.pop()
        if _is_secret(node):
            return True
        if isinstance(node, Ref):
            if node.name in seen:
                continue
            seen.add(node.name)
        pending.extend(_children(api, node))
    return False


def operation_has_secret(api: Api, operation: Operation) -> bool:
    """Whether any parameter of ``operation`` can carry a ``format: password`` value."""
    return any(has_secret(api, param.type) for param in operation.params)


def redact(api: Api, expr: TypeExpr | TypeDef, value: Any) -> Any:
    """Return ``value`` with every string a ``format: password`` type covers set to ``***``.

    The walk follows the value, which is finite, so recursive types end. A union is
    masked by every variant that fits, since the chosen one is not recorded.
    """
    if value is None:
        return None
    match expr:
        case Primitive():
            return MASK if _is_secret(expr) and value != "" else value
        case Nullable(inner=inner) | Alias(target=inner):
            return redact(api, inner, value)
        case Ref(name=name):
            definition = _definition(api, name)
            return value if definition is None else redact(api, definition, value)
        case ListOf(item=item) if isinstance(value, list | tuple):
            return [redact(api, item, v) for v in value]
        case MapOf(value=inner) if isinstance(value, Mapping):
            return {k: redact(api, inner, v) for k, v in value.items()}
        case Record() if isinstance(value, Mapping):
            return _redact_record(api, expr, value)
        case Union():
            for variant in expr.variants:
                value = redact(api, variant.type, value)
            return value
        case _:
            return value


def _redact_record(api: Api, record: Record, value: Mapping[str, Any]) -> dict[str, Any]:
    known: dict[str, TypeExpr] = {}
    for member in record.fields:
        known[member.name] = member.type
        known[member.wire] = member.type
    masked: dict[str, Any] = {}
    for key, item in value.items():
        if key in known:
            masked[key] = redact(api, known[key], item)
        elif record.additional is not None:
            masked[key] = redact(api, record.additional, item)
        else:
            masked[key] = item
    return masked


def redact_arguments(
    api: Api, operation: Operation, arguments: Mapping[str, Any]
) -> dict[str, Any]:
    """Return ``arguments`` with the secrets of every parameter masked."""
    types = {param.name: param.type for param in operation.params}
    return {
        name: redact(api, types[name], value) if name in types else value
        for name, value in arguments.items()
    }


__all__ = ["MASK", "has_secret", "operation_has_secret", "redact", "redact_arguments"]
