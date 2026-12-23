"""``--pick`` and the MCP ``pick`` argument: keep some keys of a result.

A response often wraps the record a caller asked for (``{"data": {"account": {...}}}``).
Picked keys are looked up in the outermost object that holds them, and a key that no
result has is an error, because a ``null`` for it would read as missing data.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any

from codapact.core.errors import CodapactError
from codapact.model.api import Api
from codapact.model.types import (
    Alias,
    ListOf,
    Nullable,
    Record,
    Ref,
    TypeExpr,
    Union,
)

STEP = re.compile(r"(?P<key>[^.\[\]]*)(?P<index>\[(?:-?\d+)?\])?")
MAX_KEYS = 30

type Path = tuple[tuple[str, str | None], ...]
"""Steps of ``a.b[0].c[]``: each a key and an index (``[0]``, ``[]`` or none)."""


class PickError(CodapactError):
    """A picked key that no result has and the contract does not declare."""


def plain(name: str) -> str:
    """``name`` without case and separators: ``displayName`` and ``display_name`` agree."""
    return re.sub(r"[^a-z0-9]", "", name.lower())


def find_key(known: Iterable[str], name: str) -> str | None:
    """Return the key ``name`` means: itself, or the only one that differs in spelling."""
    names = list(known)
    if name in names:
        return name
    wanted = plain(name)
    close = [k for k in names if wanted and plain(str(k)) == wanted]
    return close[0] if len(close) == 1 else None


def parse(fields: str) -> dict[str, Path]:
    """Return the path of each comma-separated name in ``fields``."""
    paths: dict[str, Path] = {}
    for name in (part.strip() for part in fields.split(",")):
        if not name:
            continue
        steps = []
        for raw in name.split("."):
            step = STEP.fullmatch(raw)
            if step is None:
                raise PickError(
                    f"pick cannot read {name!r}; it takes keys such as name, a.b, a[0] or a[].b"
                )
            steps.append((step.group("key"), step.group("index")))
        paths[name] = tuple(steps)
    return paths


# ---------------------------------------------------------------- the contract's side


class Shape:
    """What the contract declares at one place in a result; empty when it says nothing."""

    def __init__(self, api: Api | None, nodes: Sequence[TypeExpr] = ()) -> None:
        """Resolve ``nodes`` to records and lists; a union stands for all its variants."""
        self.api = api
        types = {definition.name: definition for definition in api.types} if api else {}
        self.records: list[Record] = []
        self.lists: list[ListOf] = []
        seen: set[str] = set()
        todo = list(nodes)
        while todo:
            node = todo.pop()
            if isinstance(node, Nullable):
                todo.append(node.inner)
            elif isinstance(node, ListOf):
                self.lists.append(node)
            elif isinstance(node, Ref) and node.name not in seen:
                seen.add(node.name)
                found = types.get(node.name)
                if isinstance(found, Record):
                    self.records.append(found)
                elif isinstance(found, Alias):
                    todo.append(found.target)
                elif isinstance(found, Union):
                    todo += [variant.type for variant in found.variants]

    @classmethod
    def of_result(cls, api: Api, operation: str, *, items: bool = False) -> Shape:
        """Return the shape of an operation's result, or of one item across its pages."""
        found = api.operation(operation)
        shape = cls(api, [found.result] if found.result is not None else [])
        if items and found.pagination is not None:
            for key in found.pagination.items:
                shape = shape.key(key)
            shape = shape.item()
        return shape

    def names(self) -> list[str]:
        """Return the keys declared here."""
        return list(dict.fromkeys(f.name for record in self.records for f in record.fields))

    def key(self, name: str) -> Shape:
        """Return what is declared under ``name``."""
        known = find_key(self.names(), name)
        return Shape(
            self.api, [f.type for record in self.records for f in record.fields if f.name == known]
        )

    def item(self) -> Shape:
        """Return what is declared for the elements of a list."""
        return Shape(self.api, [node.item for node in self.lists])

    def at(self, path: Path) -> Shape:
        """Return what is declared at the end of ``path``."""
        shape = self
        for key, index in path:
            shape = shape.key(key) if key else shape
            shape = shape.item() if index else shape
        return shape

    def declares(self, path: Path) -> bool:
        """Whether the contract has ``path``, so that its absence is an answer."""
        shape = self
        for key, index in path:
            if key:
                if find_key(shape.names(), key) is None:
                    return False
                shape = shape.key(key)
            shape = shape.item() if index else shape
        return True


# ---------------------------------------------------------------- the data's side


FOUND, UNKNOWN, ABSENT = "found", "unknown", "absent"


def read(value: Any, path: Path) -> tuple[Any, str]:
    """Return what ``path`` leads to in ``value`` and whether the key exists.

    ``unknown`` means the data cannot tell: a ``null`` or an empty list on the way.
    """
    if not path:
        return value, FOUND
    (key, index), rest = path[0], path[1:]
    if key:
        if value is None:
            return None, UNKNOWN
        known = find_key(value, key) if isinstance(value, dict) else None
        if known is None:
            return None, ABSENT
        value = value[known]
    if index is None:
        return read(value, rest)
    if value is None:
        return ([] if index == "[]" else None), UNKNOWN
    if not isinstance(value, list):
        return None, ABSENT
    if index != "[]":
        position = int(index[1:-1])
        if not -len(value) <= position < len(value):
            return None, UNKNOWN
        return read(value[position], rest)
    results = [read(item, rest) for item in value]
    states = {state for _, state in results}
    state = FOUND if FOUND in states else ABSENT if ABSENT in states else UNKNOWN
    if any(i == "[]" for _, i in rest):
        return [x for found, _ in results for x in (found or ())], state
    return [found for found, _ in results], state


@dataclass(slots=True)
class Level:
    """One object, or list of objects, that picked keys may belong to."""

    where: Path
    value: Any
    shape: Shape

    @property
    def records(self) -> list[dict[str, Any]]:
        """The objects here."""
        found = self.value if isinstance(self.value, list) else [self.value]
        return [item for item in found if isinstance(item, dict)]


def levels(value: Any, shape: Shape) -> Iterator[Level]:
    """Yield ``value`` and what it wraps, outermost first.

    An object with one key is a wrapper. One with more keys may still wrap a list of rows
    or a record (``{"items": [...], "total": 2}``) unless two wrappers already led to it:
    then it is the record itself, and its lists belong to it.
    """
    wrappers = 0
    where: Path = ()
    while True:
        if isinstance(value, list):
            shape = shape.item()
        yield Level(where, value, shape)
        if not isinstance(value, dict) or wrappers > 3:
            return
        only = len(value) == 1
        if not only and wrappers > 1:
            return
        lists = [k for k, v in value.items() if isinstance(v, list)]
        objects = [k for k, v in value.items() if isinstance(v, dict)]
        if len(lists) == 1:
            key = lists[0]
        elif not lists and len(objects) == 1 and (only or wrappers):
            key = objects[0]
        elif only and next(iter(value.values())) is None:
            key = next(iter(value))  # {"user": null}: there is no such record
        else:
            return
        value, shape, where = value[key], shape.key(key), (*where, (key, None))
        wrappers = wrappers + 1 if only else 4


@dataclass(slots=True)
class Picker:
    """Keeps the picked keys of results and remembers which of them exist."""

    paths: dict[str, Path]
    shape: Shape
    around: list[Level] = field(default_factory=list)
    seen: dict[str, set[str]] = field(default_factory=dict)
    sample: dict[str, Any] = field(default_factory=dict)

    def item(self, value: Any) -> Any:
        """Return ``value`` with only the picked keys; anything but an object stays as is."""
        if isinstance(value, list):
            return [self.item(entry) for entry in value]
        if not isinstance(value, dict):
            return value
        self.sample = self.sample or value
        kept = {}
        for name, path in self.paths.items():
            kept[name], state = read(value, path)
            self.seen.setdefault(name, set()).add(state)
        return kept

    def result(self, value: Any) -> Any:
        """Pick from a whole response: in the outermost object that has one of the keys."""
        if not isinstance(value, dict | list):
            return value
        found = list(levels(value, self.shape))
        heads = [path[:1] for path in self.paths.values()]
        chosen = next((level for level in found if self._fits(level, heads)), None)
        if chosen is None:
            if isinstance(value, list) and not self._objects(value):
                return value  # a list of plain values, or none at all
            chosen = found[-1]
            if chosen.value is None:
                return value
            self.around = found[:-1]
        self.shape = chosen.shape
        picked = self.item(chosen.value)
        if chosen.value == []:  # no data to look the keys up in, so only the contract can
            for name in self.paths:
                self.seen.setdefault(name, set()).add(ABSENT if self.shape.names() else UNKNOWN)
        self.check()
        return picked

    @staticmethod
    def _objects(value: list[Any]) -> bool:
        return any(isinstance(item, dict) for item in value)

    @staticmethod
    def _fits(level: Level, heads: Sequence[Path]) -> bool:
        return any(
            level.shape.declares(((head[0][0], None),))
            or any(read(record, head)[1] != ABSENT for record in level.records)
            for head in heads
            if head[0][0]
        )

    def check(self) -> None:
        """Refuse keys that no result had, unless the contract says they are optional."""
        unknown = [
            name
            for name, path in self.paths.items()
            if ABSENT in self.seen.get(name, ())
            and FOUND not in self.seen[name]
            and not self.shape.declares(path)
        ]
        if unknown:
            raise PickError(self._explain(unknown))

    def _explain(self, unknown: Sequence[str]) -> str:
        here = list(dict.fromkeys([*self.sample, *self.shape.names()]))
        nested = [
            f"{key}{'[]' if isinstance(value, list) else ''}.{inner}"
            for key, value in self.sample.items()
            for entry in [value[0] if isinstance(value, list) and value else value]
            if isinstance(entry, dict)
            for inner in entry
        ]
        close = []
        for name in unknown:
            *_, (last, _index) = self.paths[name]
            same = [path for path in nested if plain(path.rpartition(".")[2]) == plain(last)]
            close += same[:3] or difflib.get_close_matches(name, [*here, *nested], n=1)
        message = f"pick: no result has the key {', '.join(map(repr, unknown))}"
        if close:
            message += f"; did you mean {', '.join(dict.fromkeys(close))}"
        lists = [here, *(list(level.value) for level in self.around if len(level.value) > 1)]
        keys = list(dict.fromkeys(str(key) for names in lists for key in names))
        more = f", ... ({len(keys)} keys)" if len(keys) > MAX_KEYS else ""
        return (
            f"{message}{'?' if close else '.'} Available keys: {', '.join(keys[:MAX_KEYS])}{more}"
        )


def picker(
    fields: str | None,
    load: Callable[[], Api] | None,
    operation: str,
    *,
    items: bool = False,
    query: str | None = None,
) -> Picker | None:
    """Return what picks ``fields`` from the results of ``operation``, or nothing to pick.

    ``items`` picks from the items across pages, ``query`` from the part of the result
    that ``--query`` selected.
    """
    paths = parse(fields or "")
    if not paths:
        return None
    api = load() if load is not None else None
    shape = Shape(None)
    if api is not None and any(op.name == operation for op in api.operations):
        shape = Shape.of_result(api, operation, items=items)
        if query:
            shape = shape.at(next(iter(parse(query).values()), ()))
            if "[]" in query:  # the matches come as a list of their own
                return Picker(paths, _listed(shape))
    return Picker(paths, shape)


def _listed(shape: Shape) -> Shape:
    nodes: list[TypeExpr] = [Ref(record.name) for record in shape.records]
    return Shape(shape.api, [ListOf(node) for node in [*nodes, *shape.lists]])


def drop_keys(value: Any, keys: Sequence[str], keep: Picker | None = None) -> Any:
    """``value`` without ``keys`` in any object, at any depth (``--slim``).

    A key also names its snake_case form, which records the contract declares use. Keys
    that ``keep`` picks by name stay.
    """
    asked = {plain(key) for path in keep.paths.values() for key, _ in path} if keep else set()
    wanted = [key for key in keys if plain(key) not in asked]
    if not wanted:
        return value
    drop = {*wanted, *(re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key).lower() for key in wanted)}

    def walk(item: Any) -> Any:
        if isinstance(item, dict):
            return {k: walk(v) for k, v in item.items() if k not in drop}
        if isinstance(item, list):
            return [walk(v) for v in item]
        return item

    return walk(value)


__all__ = ["PickError", "Picker", "Shape", "drop_keys", "parse", "picker"]
