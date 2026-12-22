"""Find and mask values of ``format: password`` types, for request traces (``--verbose``).

Masking happens on the arguments, before a request is encoded: the traced URL is built
from a copy whose secret strings are replaced with ``***``, so no encoding of a secret
(URL, JSON in a query value, ``deepObject`` keys) can slip past a text search.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Collection, Iterable, Mapping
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
    ScalarKind,
    TypeDef,
    TypeExpr,
    Union,
)

MASK = "***"
PLACEHOLDER = f"codapact-redacted-{secrets.token_hex(8)}"
"""What a masked value is while a URL is built: URL-safe, so encoding leaves it intact,
and unique, so swapping it for ``MASK`` afterwards touches nothing else."""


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


def redact(api: Api, expr: TypeExpr | TypeDef, value: Any, mask: str = MASK) -> Any:
    """Return ``value`` with every string a ``format: password`` type covers set to ``mask``.

    ``value`` is wire-encoded (record keys are wire names). The walk follows the value,
    which is finite, so recursive types end. A union is masked by every variant that
    fits, since the chosen one is not recorded; record variants are merged key by key,
    so nested unions cost one walk, not one per variant.
    """
    return _redact(api, (expr,), value, mask)


def _resolve(api: Api, types: Iterable[TypeExpr | TypeDef]) -> list[TypeExpr | TypeDef]:
    """Expand references, aliases, nullables and unions into distinct concrete types."""
    found: list[TypeExpr | TypeDef] = []
    pending = list(types)
    seen: set[str] = set()
    while pending:
        node = pending.pop(0)
        match node:
            case Nullable(inner=inner) | Alias(target=inner):
                pending.append(inner)
            case Ref(name=name) if name not in seen:
                seen.add(name)
                definition = _definition(api, name)
                if definition is not None:
                    pending.append(definition)
            case Union():
                pending.extend(v.type for v in node.variants)
            case Ref():
                pass
            case _ if node not in found:
                found.append(node)
    return found


def _redact(api: Api, types: tuple[TypeExpr | TypeDef, ...], value: Any, mask: str) -> Any:
    if value is None:
        return None
    kinds = _resolve(api, types)
    if not isinstance(value, list | tuple | Mapping):  # numbers too: they are sent as text
        return mask if value != "" and any(_is_secret(k) for k in kinds) else value
    if any(
        isinstance(k, Primitive) and _is_secret(k) and k.scalar is ScalarKind.ANY for k in kinds
    ):
        return mask  # an untyped secret may be a list or object: hide all of it
    if isinstance(value, list | tuple):
        items = tuple(k.item for k in kinds if isinstance(k, ListOf))
        return [_redact(api, items, v, mask) for v in value] if items else value
    return _redact_mapping(api, kinds, value, mask)


def _redact_mapping(
    api: Api, kinds: list[TypeExpr | TypeDef], value: Mapping[str, Any], mask: str
) -> dict[str, Any]:
    by_key: dict[str, list[TypeExpr]] = {}
    extra: list[TypeExpr] = []
    for kind in kinds:
        if isinstance(kind, MapOf):
            extra.append(kind.value)
        elif isinstance(kind, Record):
            for member in kind.fields:
                by_key.setdefault(member.wire, []).append(member.type)
            if kind.additional is not None:
                extra.append(kind.additional)
    masked: dict[str, Any] = {}
    for key, item in value.items():
        candidates = by_key.get(key, []) + extra  # every reading that may apply
        masked[key] = _redact(api, tuple(candidates), item, mask) if candidates else item
    return masked


def redact_arguments(
    api: Api,
    operation: Operation,
    arguments: Mapping[str, Any],
    only: Collection[str],
    mask: str = MASK,
) -> dict[str, Any]:
    """Return ``arguments`` with the secrets of the parameters named in ``only`` masked."""
    types = {param.name: param.type for param in operation.params}
    return {
        name: redact(api, types[name], value, mask) if name in types and name in only else value
        for name, value in arguments.items()
    }


_HIDDEN_KEYS = (
    r"(?:proxy-)?authorization|x-api-key|api[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"id[_-]?token|client[_-]?secret|password|passwd|secret|session|token"
)
SECRET_NAMES = re.compile(rf"{_HIDDEN_KEYS}|cookie", re.IGNORECASE)
_HEADERS = re.compile(
    r"(?i)\b((?:set-)?cookie[ \t]*:[ \t]*)(?=\S)[^\r\n]+"
    r"|\b((?:proxy-)?authorization[ \t]*:[ \t]*)[^\s,;]+(?:[ \t]+[^\s,;]+)?"
)
"""Every cookie on the line; the scheme of an authorization, whatever it is, and its value."""
_PAIRS = re.compile(
    rf"(?<![\w.-])((?=[\w.-]*(?:{_HIDDEN_KEYS}|cookie))[\w.-]+)([\"']?[ \t]*[:=][ \t]*)"
    r"(\"[^\"]*\"|'[^']*'|\[[^\]]*\]|(?:(?:bearer|basic|digest|token)[ \t]+)?[^\s,;&}]+)",
    re.IGNORECASE,
)


def mask_pairs(text: str) -> str:
    """Mask the values of credential-looking ``name=value`` and ``name: value`` pairs."""
    text = _HEADERS.sub(r"\1\2***", text)
    return _PAIRS.sub(r"\1\2***", text)


__all__ = [
    "MASK",
    "PLACEHOLDER",
    "SECRET_NAMES",
    "has_secret",
    "mask_pairs",
    "operation_has_secret",
    "redact",
    "redact_arguments",
]
