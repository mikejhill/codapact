"""Combine several semantic models into one (``sources:`` in ``codapact.yaml``).

Each part keeps its own operations and types under a source name:

- operations move under a namespace named after the source (unless the part has none);
- an operation name two parts share becomes ``<source>_<name>`` in each (recorded under
  the ``MERGED_NAMES`` extension, so methods and commands keep the source's name);
- a type name two parts define becomes ``<Source><Name>`` in each, references included;
- auth schemes are united by name, and a name must mean the same scheme everywhere;
- the first part's servers are the API's servers.
"""

from __future__ import annotations

import dataclasses
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from urllib.parse import urlsplit

from codapact.core.diagnostics import Diagnostics
from codapact.core.naming import Name
from codapact.model.api import Api, AuthKind, AuthScheme, Operation
from codapact.model.rewrite import rename_types
from codapact.model.types import TypeDef
from codapact.model.values import JsonValue

MERGED_NAMES = "codapact.merged_names"
"""``Api.extensions`` key: operation names the merge prefixed, mapped to the original."""


@dataclass(frozen=True, slots=True)
class Part:
    """One shaped model and the name it is merged under."""

    name: str
    api: Api
    namespace: tuple[str, ...] = ()
    """Namespace prefix for the part's operations; empty keeps them where they are."""


def merge(
    parts: Sequence[Part],
    diagnostics: Diagnostics,
    *,
    name: str = "",
    version: str = "",
    docs: str = "",
) -> Api:
    """Merge ``parts`` into one ``Api``; problems are reported to ``diagnostics``."""
    if not parts:
        raise ValueError("merge needs at least one part")
    op_counts = Counter(op.name for part in parts for op in part.api.operations)
    type_counts = Counter(d.name for part in parts for d in part.api.types)
    operations: list[Operation] = []
    types: list[TypeDef] = []
    renamed: dict[str, JsonValue] = {}
    for part in parts:
        api = part.api
        clashes = {d.name for d in api.types if type_counts[d.name] > 1}
        if clashes:
            prefix = Name.parse(part.name).pascal
            api = rename_types(api, {n: prefix + n for n in clashes})
        types.extend(api.types)
        prefix = Name.parse(part.name).snake
        for op in api.operations:
            unique = f"{prefix}_{op.name}" if op_counts[op.name] > 1 else op.name
            if unique != op.name:
                renamed[unique] = op.name
            namespace = (*part.namespace, *op.namespace)
            operations.append(dataclasses.replace(op, name=unique, namespace=namespace))
    first = parts[0].api
    urls = [s.url for s in first.servers]
    for part in parts[1:]:
        if not part.api.servers and urls and urlsplit(urls[0]).path.strip("/"):
            diagnostics.warning(
                "merge.servers",
                f"source {part.name!r} declares no server; its paths will be sent under "
                f"{urls[0]} (shape it with server:)",
            )
        elif part.api.servers and [s.url for s in part.api.servers] != urls:
            diagnostics.warning(
                "merge.servers",
                f"source {part.name!r} has other servers than {parts[0].name!r}; its "
                "operations will be sent to the first source's server (shape it with server:)",
            )
    return Api(
        name=name or first.name,
        version=version or "; ".join(f"{p.name} {p.api.version}" for p in parts if p.api.version),
        operations=tuple(operations),
        types=tuple(types),
        auth_schemes=_schemes(parts, diagnostics),
        servers=first.servers,
        docs=docs or first.docs,
        source="; ".join(p.api.source for p in parts if p.api.source),
        extensions=(
            *(e for p in parts for e in p.api.extensions),
            *(((MERGED_NAMES, renamed),) if renamed else ()),
        ),
    )


def _schemes(parts: Sequence[Part], diagnostics: Diagnostics) -> tuple[AuthScheme, ...]:
    schemes: dict[str, tuple[str, AuthScheme]] = {}
    for part in parts:
        for scheme in part.api.auth_schemes:
            seen = schemes.get(scheme.name)
            if seen is None:
                schemes[scheme.name] = (part.name, scheme)
            elif not _same_scheme(seen[1], scheme):
                diagnostics.error(
                    "merge.auth",
                    f"auth scheme {scheme.name!r} differs between sources {seen[0]!r} and "
                    f"{part.name!r}; give one a different name or shape both alike with auth:",
                )
    return tuple(scheme for _, scheme in schemes.values())


def _same_scheme(one: AuthScheme, other: AuthScheme) -> bool:
    """Equal schemes; docs only matter for custom schemes, where they are the identity.

    The order of OAuth flows and of their scopes does not matter.
    """
    if one.kind is AuthKind.CUSTOM:
        return one == other
    return _canonical(one) == _canonical(other)


def _canonical(scheme: AuthScheme) -> AuthScheme:
    flows = sorted(
        (dataclasses.replace(f, scopes=tuple(sorted(set(f.scopes)))) for f in scheme.flows),
        key=lambda f: f.kind.value,
    )
    return dataclasses.replace(scheme, docs="", flows=tuple(flows))


def forget_merged_names(api: Api, names: Iterable[str]) -> Api:
    """Drop ``names`` from the merge's record: a shape step renamed those operations."""
    gone = set(names)
    extensions = tuple(
        (key, {k: v for k, v in value.items() if k not in gone})
        if key == MERGED_NAMES and isinstance(value, dict)
        else (key, value)
        for key, value in api.extensions
    )
    return dataclasses.replace(api, extensions=extensions)
