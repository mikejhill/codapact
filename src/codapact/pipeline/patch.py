"""JSON Patch (RFC 6902) for contracts: ``patch:`` on a source.

Upstream contracts have bugs a shape step cannot reach (a query parameter declared as an
object, a response with no schema). A patch edits the parsed contract before it is
translated, so it survives ``codapact sync`` replacing the pinned file::

    patch:
      - op: replace
        path: /paths/~1rest~1agile~11.0~1board~1{boardId}~1sprint/get/parameters/3/schema
        value: {type: string}

Operations: ``add``, ``remove``, ``replace``, ``move``, ``copy`` and ``test``. Paths are
JSON Pointers (RFC 6901: ``~1`` is ``/``, ``~0`` is ``~``; ``-`` appends to a list).
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from codapact.core.errors import ConfigError

OPERATIONS = frozenset({"add", "remove", "replace", "move", "copy", "test"})
_POINTER = re.compile(r"(/([^~/]|~[01])*)*")
"""RFC 6901: ``~`` only as ``~0`` or ``~1``."""
_INDEX = re.compile(r"0|[1-9][0-9]*", re.ASCII)


def check(ops: Any, where: str) -> tuple[dict[str, Any], ...]:
    """Validate the shape of a patch (``where`` names it in errors)."""
    if not isinstance(ops, list):
        raise ConfigError(f"{where} must be a list of JSON Patch operations")
    checked = []
    for index, op in enumerate(ops):
        at = f"{where}[{index}]"
        if (
            not isinstance(op, Mapping)
            or not isinstance(op.get("op"), str)
            or op["op"] not in OPERATIONS
        ):
            raise ConfigError(f"{at}: op must be one of {', '.join(sorted(OPERATIONS))}")
        needs = {"path"} | ({"value"} if op["op"] in {"add", "replace", "test"} else set())
        needs |= {"from"} if op["op"] in {"move", "copy"} else set()
        if needs - set(op):
            raise ConfigError(f"{at}: {op['op']} needs {', '.join(sorted(needs))}")
        for key in {"path", "from"} & needs:
            if not isinstance(op[key], str) or not _POINTER.fullmatch(op[key]):
                raise ConfigError(f"{at}: {key} must be a JSON Pointer such as /paths/~1pets")
        checked.append(dict(op))
    return tuple(checked)


def apply(document: Any, ops: Sequence[Mapping[str, Any]], where: str = "patch") -> Any:
    """Return ``document`` with ``ops`` applied; the input is not changed."""
    result = copy.deepcopy(document)
    for index, op in enumerate(ops):
        try:
            result = _apply(result, op)
        except (KeyError, IndexError, TypeError, ValueError) as error:
            reason = error.args[0] if error.args else type(error).__name__
            raise ConfigError(f"{where}[{index}] ({op['op']} {op['path']}): {reason}") from None
    return result


def _apply(document: Any, op: Mapping[str, Any]) -> Any:
    kind = op["op"]
    if kind == "test":
        if not _same(_get(document, op["path"]), op["value"]):
            raise ValueError("value differs")
        return document
    if kind in {"move", "copy"}:
        value = copy.deepcopy(_get(document, op["from"]))
        if kind == "move" and op["from"] == op["path"]:
            return document
        if kind == "move":
            if (op["path"] + "/").startswith(op["from"] + "/") and op["path"] != op["from"]:
                raise ValueError("cannot move a value into itself")
            document = _remove(document, op["from"])
        return _add(document, op["path"], value)
    if kind == "remove":
        return _remove(document, op["path"])
    if kind == "replace":
        _get(document, op["path"])  # must exist
        if op["path"] == "":
            return copy.deepcopy(op["value"])
        parent, last = _parent(document, op["path"])
        # In place: object member order can matter to the translator (media types).
        parent[_index(parent, last) if isinstance(parent, list) else last] = copy.deepcopy(
            op["value"]
        )
        return document
    return _add(document, op["path"], copy.deepcopy(op["value"]))


def _same(one: Any, other: Any) -> bool:
    """JSON equality: ``false`` is not ``0``, ``1`` is ``1.0`` (RFC 6902 ``test``)."""
    if isinstance(one, bool) or isinstance(other, bool):
        return isinstance(one, bool) and isinstance(other, bool) and one == other
    if isinstance(one, int | float) and isinstance(other, int | float):
        return one == other
    if isinstance(one, dict) and isinstance(other, dict):
        return one.keys() == other.keys() and all(_same(one[k], other[k]) for k in one)
    if isinstance(one, list) and isinstance(other, list):
        return len(one) == len(other) and all(_same(a, b) for a, b in zip(one, other, strict=True))
    return type(one) is type(other) and one == other


def _tokens(pointer: str) -> list[str]:
    if pointer == "":
        return []
    return [t.replace("~1", "/").replace("~0", "~") for t in pointer[1:].split("/")]


def _index(container: list[Any], step: str, *, append: bool = False) -> int:
    if append and step == "-":
        return len(container)
    if not _INDEX.fullmatch(step):
        raise ValueError(f"{step!r} is not a list index")
    index = int(step)
    if index > len(container) or (index == len(container) and not append):
        raise IndexError(f"index {index} is out of range")
    return index


def _get(document: Any, pointer: str) -> Any:
    here = document
    for token in _tokens(pointer):
        if isinstance(here, list):
            here = here[_index(here, token)]
        elif isinstance(here, dict):
            if token not in here:
                raise KeyError(f"{token!r} is not there")
            here = here[token]
        else:
            raise TypeError(f"{json.dumps(token)} is below a {type(here).__name__}")
    return here


def _parent(document: Any, pointer: str) -> tuple[Any, str]:
    tokens = _tokens(pointer)
    if not tokens:
        raise ValueError("the whole document cannot be added to or removed")
    parent = _get(document, "".join("/" + _escape(t) for t in tokens[:-1]))
    return parent, tokens[-1]


def _escape(token: str) -> str:
    return token.replace("~", "~0").replace("/", "~1")


def _add(document: Any, pointer: str, value: Any) -> Any:
    if pointer == "":
        return value
    parent, last = _parent(document, pointer)
    if isinstance(parent, list):
        parent.insert(_index(parent, last, append=True), value)
    elif isinstance(parent, dict):
        parent[last] = value
    else:
        raise TypeError(f"cannot add below a {type(parent).__name__}")
    return document


def _remove(document: Any, pointer: str) -> Any:
    parent, last = _parent(document, pointer)
    if isinstance(parent, list):
        del parent[_index(parent, last)]
    elif isinstance(parent, dict):
        if last not in parent:
            raise KeyError(f"{last!r} is not there")
        del parent[last]
    else:
        raise TypeError(f"cannot remove below a {type(parent).__name__}")
    return document
