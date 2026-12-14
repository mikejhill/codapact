"""Generic, immutable rewrites over model trees."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterator, Mapping
from typing import Any

from codapact.model.api import Api, HttpBinding, Operation, ParamLocation
from codapact.model.types import (
    Alias,
    Literal,
    Nullable,
    Primitive,
    Ref,
    ScalarKind,
    TypeDef,
    TypeExpr,
    Union,
    definition_refs,
    walk_refs,
)


def unwrap(api: Api, expr: TypeExpr) -> TypeExpr:
    """Strip ``Nullable`` and follow references to aliases until something else remains."""
    seen: set[str] = set()
    while True:
        if isinstance(expr, Nullable):
            expr = expr.inner
            continue
        if isinstance(expr, Ref) and expr.name not in seen:
            seen.add(expr.name)
            definition = next((d for d in api.types if d.name == expr.name), None)
            if isinstance(definition, Alias):
                expr = definition.target
                continue
        return expr


def admits_null(api: Api, expr: TypeExpr) -> bool:
    """Whether ``expr`` accepts JSON ``null``, through aliases and union variants.

    True for ``Nullable``, ``Literal(None)``, the ``any`` scalar, and a union with such a
    variant: the types the codec lets ``None`` through for.
    """
    seen: set[str] = set()
    pending = [expr]
    while pending:
        current = pending.pop()
        match current:
            case Nullable():
                return True
            case Literal(value=None):
                return True
            case Primitive(scalar=ScalarKind.ANY):
                return True
            case Ref(name=name) if name not in seen:
                seen.add(name)
                definition = next((d for d in api.types if d.name == name), None)
                if isinstance(definition, Alias):
                    pending.append(definition.target)
                elif isinstance(definition, Union):
                    pending.extend(v.type for v in definition.variants)
    return False


def carries_null(api: Api, operation: Operation, param: str) -> bool:
    """Whether a JSON ``null`` for ``param`` reaches the wire.

    True for a JSON request body (or a field of one) and for non-HTTP bindings such as
    GraphQL variables. Query, header, cookie, and path values and form or multipart
    bodies drop null or cannot spell it.
    """
    binding = operation.binding(HttpBinding)
    if binding is None:
        return True
    placement = next((p for p in binding.params if p.param == param), None)
    if placement is None or placement.location is not ParamLocation.BODY:
        return False
    media = (binding.request_media_type or "application/json").split(";")[0].strip().lower()
    return media == "application/json" or media.endswith("+json")


def rewrite(node: Any, fn: Callable[[Any], Any]) -> Any:
    """Rebuild ``node`` bottom-up, replacing each dataclass node with ``fn(node)``."""
    if dataclasses.is_dataclass(node) and not isinstance(node, type):
        changes = {}
        for f in dataclasses.fields(node):
            value = getattr(node, f.name)
            updated = rewrite(value, fn)
            if updated is not value:
                changes[f.name] = updated
        rebuilt = dataclasses.replace(node, **changes) if changes else node
        return fn(rebuilt)
    if isinstance(node, tuple):
        items = tuple(rewrite(v, fn) for v in node)
        return node if all(a is b for a, b in zip(items, node, strict=True)) else items
    return node


def iter_nodes(node: Any) -> Iterator[Any]:
    """Yield every dataclass node in a model tree, parents first."""
    if dataclasses.is_dataclass(node) and not isinstance(node, type):
        yield node
        for f in dataclasses.fields(node):
            yield from iter_nodes(getattr(node, f.name))
    elif isinstance(node, tuple):
        for item in node:
            yield from iter_nodes(item)


def rename_types(api: Api, mapping: Mapping[str, str]) -> Api:
    """Rename definitions and every reference to them."""

    def visit(node: Any) -> Any:
        if isinstance(node, Ref) and node.name in mapping:
            return Ref(mapping[node.name])
        if isinstance(node, TypeDef) and node.name in mapping:
            return dataclasses.replace(node, name=mapping[node.name])
        return node

    return rewrite(api, visit)


def reachable_types(api: Api, operations: tuple[Operation, ...] | None = None) -> set[str]:
    """Return every definition reachable from the given (default: all) operations."""
    definitions = {d.name: d for d in api.types}
    pending: list[str] = []
    for operation in api.operations if operations is None else operations:
        exprs = [p.type for p in operation.params] + [e.type for e in operation.errors]
        exprs.append(operation.result)
        for expr in exprs:
            if expr is not None:
                pending.extend(walk_refs(expr))
    seen: set[str] = set()
    while pending:
        name = pending.pop()
        if name in seen or name not in definitions:
            continue
        seen.add(name)
        pending.extend(definition_refs(definitions[name]))
    return seen
