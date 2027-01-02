"""``--pick`` and the MCP ``pick`` argument: keep some keys of a result.

A response often wraps the record a caller asked for (``{"data": {"account": {...}}}``).
Picked keys are looked up in the outermost object that holds them, and a key that no
result has is an error, because a ``null`` for it would read as missing data.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from codapact.core.errors import CodapactError
from codapact.core.naming import Name
from codapact.model.api import Api
from codapact.model.types import (
    Alias,
    Field,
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

STEP = re.compile(r"(?P<key>[^.\[\]]*)(?P<index>\[(?:-?\d{1,9})?\])?")
MAX_KEYS = 30
EARLY = 100
"""How many items may lack a key the contract does not declare before paging stops."""
MAX_DEPTH = 10
"""Lists and objects to go through for ``Shape.places``: more than ``levels`` ever does."""
ON_REQUEST = (
    "The API may send a key only when asked: if there is an argument such as fields, expand "
    "or include, name the key there."
)

type Path = tuple[tuple[str, str | None], ...]
"""Steps of ``a.b[0].c[]``: each a key and an index (``[0]``, ``[]`` or none)."""


class PickError(CodapactError):
    """A picked key that no result has and the contract does not declare."""


def plain(name: str) -> str:
    """``name`` without case and separators: ``displayName`` and ``display_name`` agree."""
    return re.sub(r"[^a-z0-9]", "", name.lower())


def find_key(known: Iterable[str], name: str) -> str | None:
    """Return the key ``name`` means: itself, or the only one that differs in spelling."""
    names = list(known)  # a custom protocol may use keys that are not text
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

    def __init__(
        self,
        api: Api | None,
        nodes: Sequence[TypeExpr] = (),
        types: Mapping[str, TypeDef] | None = None,
    ) -> None:
        """Resolve ``nodes`` to records and lists; a union stands for all its variants.

        ``types`` is the index of the API's types, when the caller has one.
        """
        self.api = api
        self.nodes = tuple(nodes)
        if types is None:
            types = {definition.name: definition for definition in api.types} if api else {}
        self.types = types
        self.records: list[Record] = []
        self.lists: list[ListOf] = []
        self.values: list[TypeExpr] = []
        """What maps, and records open to more keys, hold under any key."""
        self.known = True
        """Whether the contract settles what is here; not for untyped values."""
        seen: set[str] = set()
        todo = list(nodes)
        if not todo:
            self.known = False
        while todo:
            node = todo.pop()
            if isinstance(node, Nullable):
                todo.append(node.inner)
            elif isinstance(node, ListOf):
                self.lists.append(node)
            elif isinstance(node, MapOf):
                self.values.append(node.value)
            elif isinstance(node, Primitive) and node.scalar is ScalarKind.ANY:
                self.known = False
            elif isinstance(node, Ref) and node.name not in seen:
                seen.add(node.name)
                found = types.get(node.name)
                if isinstance(found, Record):
                    self.records.append(found)
                    if found.additional is not None:
                        self.values.append(found.additional)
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

    def holds_records(self) -> bool:
        """Whether this is a record or a list of records."""
        return bool(self.records or self.item().records)

    def holds_object(self) -> bool:
        """Whether this is an object: a record or a map."""
        return bool(self.records or self.values)

    def key(self, name: str) -> Shape:
        """Return what is declared under ``name``."""
        known = find_key(self.names(), name)
        if known is None:
            return Shape(self.api, self.values, self.types)
        return Shape(
            self.api,
            [f.type for record in self.records for f in record.fields if f.name == known],
            self.types,
        )

    def item(self) -> Shape:
        """Return what is declared for the elements of a list."""
        return Shape(self.api, [node.item for node in self.lists], self.types)

    def items_of(self, rows: Any) -> Shape:
        """Return what is declared for the objects in ``rows``, a list or lists of lists."""
        shape = self.item()
        while isinstance(rows, list) and rows and isinstance(rows[0], list):
            rows, shape = rows[0], shape.item()
        return shape

    def at(self, path: Path) -> Shape:
        """Return what is declared at the end of ``path``."""
        shape = self
        for key, index in path:
            shape = shape.key(key) if key else shape
            shape = shape.item() if index else shape
        return shape

    def declares(self, path: Path) -> bool | None:
        """Whether the contract has ``path``; ``None`` when it does not settle that."""
        shape = self
        certain: bool | None = True
        for key, index in path:
            if key:
                certain = True if find_key(shape.names(), key) is not None else None
                if certain is None and not shape.values:
                    return False if shape.known else None
                shape = shape.key(key)
            if index:
                if not shape.lists:
                    return False if shape.known else None
                shape = shape.item()
        return certain

    def misspells(self, path: Path) -> bool:
        """Whether ``path`` has an undeclared key much like a declared one."""
        shape = self
        for key, index in path:
            names = shape.names()
            if key and find_key(names, key) is None and not shape.values:
                return bool(difflib.get_close_matches(key, names, n=1))
            shape = shape.at(((key, index),))
        return False

    def forbids(self, path: Path) -> bool:
        """Whether the contract leaves no room for ``path`` in any variant, whatever the data."""
        shape = self
        for key, index in path:
            if key:
                if not shape.known or shape.values or shape.lists:
                    return False
                found = [_spelled(record, key) for record in shape.records]
                if any(
                    not fields and not record.closed
                    for record, fields in zip(shape.records, found, strict=True)
                ):
                    return False
                if not any(found):
                    return bool(shape.records)
                types = [f.type for fields in found for f in fields]
                shape = Shape(self.api, types, self.types)
            shape = shape.item() if index else shape
        return False

    def places(self, *, slimmed: bool = False) -> Iterator[Shape]:
        """Yield each object in here that ``levels`` might pick from, whatever the data.

        ``slimmed`` says that ``--slim`` takes away the ``id`` at which ``levels`` stops.
        """
        todo: list[tuple[Shape, int, bool]] = [(self, 0, False)]
        seen: set[str] = set()  # not the nodes: a literal may hold an unhashable value
        while todo:
            shape, depth, listed = todo.pop(0)
            if (same := f"{listed}{shape.nodes!r}") in seen or depth > MAX_DEPTH:
                continue
            seen.add(same)
            if shape.holds_object() or not shape.known:
                yield shape
            if shape.lists:
                todo.append((shape.item(), depth + 1, True))
            entity = shape.records and all(_is_entity(record) for record in shape.records)
            if listed or (entity and not slimmed):  # ``levels`` goes no further
                continue
            todo += [
                (inner, depth + 1, False)
                for inner in (shape.key(name) for name in shape.names())
                if inner.holds_object() or inner.lists or not inner.known
            ]


def _spelled(record: Record, key: str) -> list[Field]:
    """Return every field ``key`` might mean, also by the API's own name for it."""
    wanted = plain(key)
    return [
        f
        for f in record.fields
        if key in (f.name, f.wire) or (wanted and wanted in (plain(f.name), plain(f.wire)))
    ]


def _is_entity(record: Record) -> bool:
    """Whether every such object has an ``id`` and more, where ``levels`` stops."""
    required = {f.name for f in record.fields if f.required}
    return "id" in required and len(required) > 1


_ENVELOPE_KEYS = frozenset({"data", "items", "results", "values"})


def keys_to_pick(shape: Shape) -> list[str]:
    """Return the keys of the record inside a result of this shape, as ``--pick`` takes them.

    Goes through envelopes as ``levels`` goes through a response. Keys an envelope
    also has are left out, because ``--pick`` would take the envelope's. Where ``--pick``
    stays at an envelope (``{"status": ..., "data": {...}}``), the keys inside are paths.
    """
    outer: set[str] = set()
    wrappers = 0
    while not shape.lists:
        names = shape.names()
        only = len(names) == 1
        if "id" in names or wrappers > 3 or (wrappers > 1 and not only):
            break
        lists = [name for name in names if shape.key(name).lists]
        objects = [name for name in names if shape.key(name).holds_object()]
        if len(lists) == 1:
            key = lists[0]
        elif not lists and len(objects) == 1 and (only or wrappers):
            key = objects[0]
        else:
            break
        inner = shape.key(key)
        if not inner.holds_records():
            break
        outer.update(names)
        shape, wrappers = inner, wrappers + 1 if only else 4
    shape = shape.item() if shape.lists else shape
    taken = {plain(name) for name in outer}  # --pick ignores case and separators
    names = [name for name in shape.names() if plain(name) not in taken]
    if "id" in names:
        return names
    held = [name for name in names if shape.key(name).holds_records()]
    inside = [name for name in held if name in _ENVELOPE_KEYS] or held
    if len(inside) != 1 or (len(names) > 3 and inside[0] not in _ENVELOPE_KEYS):
        return names
    (key,) = inside
    step = f"{key}[]" if shape.key(key).lists else key
    inner = shape.key(key)
    inner = inner.item() if inner.lists else inner
    return [f"{step}.{name}" for name in inner.names()] + [name for name in names if name != key]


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
        found, todo = [], [self.value]
        while todo:
            value = todo.pop()
            if isinstance(value, list):
                todo += reversed(value)
            elif isinstance(value, dict):
                found.append(value)
        return found


def levels(value: Any, shape: Shape) -> Iterator[Level]:
    """Yield ``value`` and what it wraps, outermost first.

    An object with one key is a wrapper. One with more keys may still wrap a list of rows
    or a record (``{"items": [...], "total": 2}``) unless it has an ``id`` or two wrappers
    already led to it: then it is the record itself, and its lists belong to it.
    """
    wrappers = 0
    where: Path = ()
    while True:
        if isinstance(value, list):
            shape = shape.items_of(value)
        yield Level(where, value, shape)
        if not isinstance(value, dict) or wrappers > 3:
            return
        only = len(value) == 1
        if not only and (wrappers > 1 or "id" in value):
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
    items: bool = False
    """Whether ``shape`` is that of one item of the lists it gets, not of the whole."""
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
        if self.items and isinstance(value, list):
            found = [Level((), value, self.shape)]
        else:
            found = list(levels(value, self.shape))
        heads = [path[0][0] for path in self.paths.values() if path[0][0]]
        # A plain wrapper that declares a key but lacks it gives way to what it wraps.
        chosen = next(
            (
                level
                for level in found
                if self._holds(level, heads)
                or (not _is_wrapper(level.value) and self._declares(level, heads))
            ),
            next((level for level in found if self._declares(level, heads)), None),
        )
        if chosen is None:
            chosen = found[-1]
            self.around = found[:-1]
        else:
            chosen = self._innermost(found[found.index(chosen) :])
        self.shape = chosen.shape
        picked = self.item(chosen.value)
        self.check()
        return value if chosen.value is None else picked

    def _innermost(self, found: Sequence[Level]) -> Level:
        """Go from a wrapper to the record inside that shares its name and has the keys.

        ``{"month": {"month": "2026-05-01", "income": 5}}``: ``month`` is the date, and
        ``month.month`` still reads it from outside.
        """
        chosen = found[0]
        for inner in found[1:]:
            more = self._count(inner) - self._count(chosen)
            if not isinstance(inner.value, dict) or more < (0 if _is_wrapper(chosen.value) else 1):
                break
            chosen = inner
        return chosen

    def _count(self, level: Level) -> int:
        """How many of the picked paths this level has or declares."""
        return sum(
            any(read(record, path)[1] != ABSENT for record in level.records)
            or bool(level.shape.declares(path))
            for path in self.paths.values()
        )

    @staticmethod
    def _holds(level: Level, heads: Sequence[str]) -> bool:
        return any(find_key(record, head) is not None for record in level.records for head in heads)

    @staticmethod
    def _declares(level: Level, heads: Sequence[str]) -> bool:
        return any(level.shape.declares(((head, None),)) for head in heads)

    def refuse_forbidden(self, slim: Sequence[str] = ()) -> None:
        """Refuse, before the request, keys that by contract no result can have.

        Most contracts let an API send more keys than they declare. Then only the data
        can tell, so a key they do not declare is not refused here. ``slim`` are the keys
        that are dropped from the result first.
        """
        slimmed = any(plain(key) == "id" for key in slim)
        places = [self.shape] if self.items else list(self.shape.places(slimmed=slimmed))
        wrong = [
            name
            for name, path in self.paths.items()
            if places and all(place.forbids(path) for place in places)
        ]
        if not wrong:
            return
        keys = self.shape.names() if self.items else keys_to_pick(self.shape)
        ends = {key.rpartition(".")[2]: key for key in reversed(keys)}
        lasts = [self.paths[name][-1][0] for name in wrong]
        close = [ends[end] for last in lasts for end in difflib.get_close_matches(last, ends, n=1)]
        raise PickError(_message("the contract does not allow the key", wrong, close, keys))

    def settled(self, rows: Iterable[Any]) -> Iterator[Any]:
        """Yield picked ``rows``, none of them before every undeclared key is found.

        A key that is neither declared nor in the first ``EARLY`` rows is refused there, so
        a wrong name costs a few pages at most and prints nothing. Rows that cannot tell (a
        ``null`` on the way to the key) are shown after that many.
        """
        doubtful = [name for name, path in self.paths.items() if not self.shape.declares(path)]
        held: list[Any] | None = []
        for row in rows:
            if held is None:
                yield row
                continue
            held.append(row)
            doubtful = [name for name in doubtful if FOUND not in self.seen.get(name, ())]
            if doubtful:
                if len(held) < EARLY:
                    continue
                self.check(doubtful, f"none of the first {EARLY} results has the key")
            yield from held
            held = None
        self.check()
        yield from held or ()

    def check(
        self, names: Iterable[str] | None = None, problem: str = "no result has the key"
    ) -> None:
        """Refuse keys that no result had, unless the contract says they are optional.

        Without data to look in (no results, or ``null`` on the way), only a key that looks
        misspelled is refused: APIs also return keys their contract does not declare.
        """
        unknown = []
        for name in self.paths if names is None else names:
            path = self.paths[name]
            states = self.seen.get(name, {UNKNOWN})
            head = path[0][0]
            extra = find_key(self.sample, head) and find_key(self.shape.names(), head) is None
            if FOUND in states:
                continue
            if ABSENT in states:
                refused = not self.shape.declares(path)
            else:
                refused = not extra and self.shape.misspells(path)
            if refused:
                unknown.append(name)
        if unknown:
            raise PickError(self._explain(unknown, problem))

    def left_out(self) -> str:
        """Say which picked keys are ``null`` because no result had them, if any.

        The contract declares them, so they may be optional, or sent only on request.
        """
        names = [
            name
            for name in self.paths
            if ABSENT in self.seen.get(name, ()) and FOUND not in self.seen[name]
        ]
        if not names:
            return ""
        return f"No result has {', '.join(map(repr, names))}, which reads as null. {ON_REQUEST}"

    def _explain(self, unknown: Sequence[str], problem: str) -> str:
        here = list(dict.fromkeys([*map(str, self.sample), *self.shape.names()]))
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
        lists = [
            here,
            *(list(level.value) for level in self.around if not _is_wrapper(level.value)),
        ]
        keys = list(dict.fromkeys(str(key) for names in lists for key in names))
        message = _message(problem, unknown, close, keys)
        heads = [self.paths[name][0][0] for name in unknown]
        declared = [head for head in heads if find_key(self.shape.names(), head) is not None]
        if any(self.sample and find_key(self.sample, head) is None for head in declared):
            message += f". {ON_REQUEST}"
        return message


def _message(problem: str, names: Sequence[str], close: Sequence[str], keys: Sequence[str]) -> str:
    message = f"pick: {problem} {', '.join(map(repr, names))}"
    if close:
        message += f"; did you mean {', '.join(dict.fromkeys(close))}"
    more = f", ... ({len(keys)} keys)" if len(keys) > MAX_KEYS else ""
    return f"{message}{'?' if close else '.'} Available keys: {', '.join(keys[:MAX_KEYS])}{more}"


def _is_wrapper(value: Any) -> bool:
    return isinstance(value, dict) and len(value) == 1


def picker(
    fields: str | None,
    load: Callable[[], Api] | None,
    operation: str,
    *,
    items: bool = False,
    extract: str | None = None,
) -> Picker | None:
    """Return what picks ``fields`` from the results of ``operation``, or nothing to pick.

    ``items`` picks from the items across pages, ``extract`` from the part of the result
    that ``--extract`` selected.
    """
    paths = parse(fields or "")
    if not paths:
        return None
    api = load() if load is not None else None
    shape = Shape(None)
    if api is not None and any(op.name == operation for op in api.operations):
        shape = Shape.of_result(api, operation, items=items)
        if extract:
            shape = _listed(shape) if items else shape
            items = False
            shape = shape.at(next(iter(parse(extract).values()), ()))
            if "[]" in extract:  # the matches come as a list of their own
                return Picker(paths, _listed(shape))
    return Picker(paths, shape, items)


def _listed(shape: Shape) -> Shape:
    return Shape(shape.api, [ListOf(node) for node in shape.nodes])


def drop_keys(value: Any, keys: Sequence[str], keep: Picker | None = None) -> Any:
    """``value`` without ``keys`` in any object, at any depth (``--slim``).

    A key also names its snake_case form, which records the contract declares use. Keys
    that ``keep`` picks by name stay.
    """
    asked = {plain(key) for path in keep.paths.values() for key, _ in path} if keep else set()
    wanted = [key for key in keys if plain(key) not in asked]
    if not wanted:
        return value
    # A leading underscore is part of the name: ``_links`` must not drop ``links``.
    names = [key for key in wanted if re.match(r"[A-Za-z0-9]", key)]
    snake = [Name.parse(key).snake for key in names]
    drop = {*wanted, *(f"n{name}" if name[0].isdigit() else name for name in snake)}

    def walk(item: Any) -> Any:
        if isinstance(item, dict):
            return {k: walk(v) for k, v in item.items() if k not in drop}
        if isinstance(item, list):
            return [walk(v) for v in item]
        return item

    return walk(value)


__all__ = ["PickError", "Picker", "Shape", "drop_keys", "keys_to_pick", "parse", "picker"]
