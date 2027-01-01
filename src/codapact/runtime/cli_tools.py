"""Built-in commands of every generated CLI: ``describe``, ``doctor``, and ``completion``.

They work from the argparse tree and the API model, so a generated program gets
them without any per-API code. ``cli.py`` wires them in; nothing here imports it.
"""

from __future__ import annotations

import argparse
import platform
import re
import time
import urllib.request
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from codapact import __version__
from codapact.core.errors import (
    CodapactError,
    ConfigError,
    PrivateAddressError,
    ResponseTooLargeError,
    TransportError,
)
from codapact.core.net import (
    HttpRequest,
    PrivateAccess,
    SafeHttpClient,
    server_url,
    validate_url,
)
from codapact.model.api import (
    Api,
    AuthKind,
    CustomBinding,
    HttpBinding,
    Operation,
    OperationKind,
    Param,
    login_check_problem,
)
from codapact.model.rewrite import returns_bytes
from codapact.model.types import (
    Enum,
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
from codapact.runtime.arguments import NULL
from codapact.runtime.auth import ChainAuth, EnvAuth
from codapact.runtime.credentials import describe_source
from codapact.runtime.errors import ApiError, AuthError, GraphQLResponseError
from codapact.runtime.picking import Shape, plain
from codapact.runtime.trust import RefusedServer

SHELLS = ("bash", "zsh", "fish", "powershell")
TYPE_NAMES = {
    "integer": "integer",
    "number": "number",
    "json_value": "json",
    "json_present": "json",
}

# ---------------------------------------------------------------- tree walking


@dataclass(frozen=True, slots=True)
class Leaf:
    """One runnable command: its words after the program name and its parser."""

    words: tuple[str, ...]
    parser: argparse.ArgumentParser
    help: str


def subcommands(
    parser: argparse.ArgumentParser,
) -> argparse._SubParsersAction[argparse.ArgumentParser] | None:
    """Return the subcommand action of ``parser``, if it has one."""
    return next(
        (a for a in parser._actions if isinstance(a, argparse._SubParsersAction)),
        None,
    )


def leaves(
    parser: argparse.ArgumentParser, words: tuple[str, ...] = (), *, hidden: bool = False
) -> Iterator[Leaf]:
    """Yield every command below ``parser`` that runs a generated handler.

    Commands the active persona hides are left out unless ``hidden``.
    """
    action = subcommands(parser)
    if action is None:
        return
    helps = {
        **getattr(action, _HIDDEN, {}),
        **{choice.dest: str(choice.help or "") for choice in action._choices_actions},
    }
    skip = set() if hidden else hidden_names(action)
    for name, child in action.choices.items():
        if name in skip:
            continue
        here = (*words, name)
        if subcommands(child) is not None:
            yield from leaves(child, here, hidden=hidden)
        elif child.get_default("handler") is not None:
            yield Leaf(here, child, helps.get(name, ""))


_HIDDEN = "_codapact_hidden"


def group_title(action: argparse._SubParsersAction[Any]) -> str:
    """A group's one-line summary from the names it shows (as the generator writes it)."""
    hidden = hidden_names(action)
    visible = [n for n in action.choices if n not in hidden]
    names = sorted(n for n in visible if subcommands(action.choices[n]) is None)
    names += sorted(f"{n} …" for n in visible if subcommands(action.choices[n]) is not None)
    if len(names) <= 4:
        return ", ".join(names)
    return f"{', '.join(names[:3])}, … ({len(names)} commands)"


def hidden_names(action: argparse._SubParsersAction[Any]) -> set[str]:
    """Names under ``action`` that the active persona hides (they still run)."""
    return set(getattr(action, _HIDDEN, ()))


def is_hidden(parser: argparse.ArgumentParser, words: Sequence[str]) -> bool:
    """Whether the command ``words`` (after the program) starts with a hidden name."""
    here = parser
    for word in words:
        action = subcommands(here)
        if action is None or word not in action.choices:
            return False
        if word in hidden_names(action):
            return True
        here = action.choices[word]
    return False


def apply_persona(parser: argparse.ArgumentParser, operations: set[str]) -> tuple[int, int]:
    """Hide every generated command whose operation is not in ``operations``.

    Hidden commands leave help, ``describe`` and completion but keep parsing, so a
    persona trims what is shown without blocking anything. A group is hidden when it
    shows no command. Returns how many commands are shown, and how many exist.
    """
    action = subcommands(parser)
    if action is None:
        return 0, 0
    shown = total = 0
    hide: set[str] = set()
    titles: dict[str, str] = {}
    for name, child in action.choices.items():
        inner = subcommands(child)
        if inner is not None:
            here, count = apply_persona(child, operations)
            if count and not here:
                hide.add(name)
            elif hidden_names(inner):
                titles[name] = group_title(inner)
        elif child.get_default("handler") is not None:
            meta = child.get_default("meta") or {}
            here, count = int(meta.get("operation") in operations), 1
            if not here:
                hide.add(name)
        else:
            continue
        shown += here
        total += count
    for choice in action._choices_actions:
        if choice.dest in titles:
            choice.help = titles[choice.dest]
    if hide:
        # Keep the hidden commands' summaries for describe COMMAND.
        kept = getattr(action, _HIDDEN, {})
        kept.update({a.dest: str(a.help or "") for a in action._choices_actions if a.dest in hide})
        setattr(action, _HIDDEN, kept)
        action._choices_actions = [a for a in action._choices_actions if a.dest not in hide]
    return shown, total


# ---------------------------------------------------------------- describe


def resolve_option(
    parser: argparse.ArgumentParser, word: str
) -> tuple[argparse.Action | None, str | None]:
    """Return the action ``word`` names on ``parser`` and any value inside the word.

    Unique long-option abbreviations count. A short-option cluster resolves to its
    first value-taking option, whose value is the rest of the cluster (``-vojson``)
    or, when nothing follows it, the next word (``-vo json``).
    """
    actions = parser._option_string_actions
    if word in actions:
        return actions[word], None
    if not word.startswith("--"):
        for index, char in enumerate(word[1:], start=2):
            action = actions.get("-" + char)
            if action is None:
                return None, None
            if action.nargs != 0:
                return action, word[index:] or None
        return actions.get("-" + word[-1]), None
    if not parser.allow_abbrev:
        return None, None
    found = {
        actions[o]
        for o in actions
        if o.startswith(word) and o[1] == "-" and not is_clear(actions[o])  # as CliParser
    }
    return (found.pop() if len(found) == 1 else None), None


_NEGATIVE_NUMBER = re.compile(r"^-\d+$|^-\d*\.\d+$")


def option_value(parser: argparse.ArgumentParser, words: Sequence[str], flag: str) -> str | None:
    """The value ``words`` give the global option ``flag``, read the way argparse reads them.

    Each word is matched against the options of the command it follows: an exact option
    wins (a command's own ``--person``), then a unique abbreviation (``--pe``). A
    command's API parameter spelled like the global (``--config`` after a command
    whose parameter is ``config``) is that parameter, not the global.
    """
    target = parser._option_string_actions.get(flag)
    if target is None:
        return None
    here, found, skip = parser, None, False
    words = list(words)
    for index, word in enumerate(words):
        if skip:
            skip = False
            continue
        if word == "--":
            break
        if not word.startswith("-") or word == "-":
            sub = subcommands(here)
            if sub is not None and word in sub.choices:
                here = sub.choices[word]
            continue
        name, eq, value = word.partition("=")
        action, inline = resolve_option(here, name)
        if action is None or action.nargs == 0:
            continue
        if inline is not None:
            value = word[len(name) - len(inline) :]  # the rest of the word, "=" included
        elif not eq:
            following = words[index + 1] if index + 1 < len(words) else ""
            if following.startswith("-") and not _NEGATIVE_NUMBER.match(following):
                following = ""  # argparse will not take an option as the value
            else:
                skip = True
            value = following
        if action.dest == target.dest:
            found = value
    return found


def _type_name(action: argparse.Action) -> str:
    if isinstance(action, argparse.BooleanOptionalAction) or action.nargs == 0:
        return "boolean"
    name = getattr(action.type, "__name__", "") if action.type is not None else ""
    return TYPE_NAMES.get(name, "string")


def is_clear(action: argparse.Action) -> bool:
    """Whether ``action`` is a ``--clear-NAME`` option, which sends JSON null."""
    return isinstance(action, argparse._StoreConstAction) and action.const is NULL


def _argument(action: argparse.Action, positional: argparse.Action | None) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "name": action.dest.removeprefix("p_"),
        "flag": action.option_strings[0] if action.option_strings else None,
        "type": _type_name(action),
        "required": bool(action.required),
        "repeated": isinstance(action, argparse._AppendAction),
    }
    if positional is not None:
        entry["positional"] = str(positional.metavar)
        entry["required"] = True
    if action.choices is not None:
        entry["choices"] = list(action.choices)
    help_text = (positional.help if positional is not None else None) or action.help or ""
    if help_text and help_text != argparse.SUPPRESS and not help_text.startswith("same as "):
        entry["description"] = help_text.replace("%%", "%")
    return entry


def plain_usage(parser: argparse.ArgumentParser) -> str:
    """Return the usage line without ANSI colors (Python 3.14 colors it on a terminal)."""
    color = getattr(parser, "color", None)
    setattr(parser, "color", False)  # noqa: B010 - the attribute only exists on 3.14+
    try:
        return parser.format_usage().removeprefix("usage: ").strip()
    finally:
        setattr(parser, "color", color)  # noqa: B010


def command_arguments(leaf: Leaf) -> list[dict[str, Any]]:
    """Describe the API arguments of one command: name, flag, type, required, nullable."""
    positionals = {a.dest: a for a in leaf.parser._actions if not a.option_strings}
    clears = {a.dest: a for a in leaf.parser._actions if is_clear(a)}
    required = {
        a.dest
        for group in leaf.parser._mutually_exclusive_groups
        if group.required
        for a in group._group_actions
    }
    arguments = []
    for action in leaf.parser._actions:
        if (
            not action.option_strings
            or not action.dest.startswith("p_")
            or action.help == argparse.SUPPRESS
            or is_clear(action)
        ):
            continue
        argument = _argument(action, positionals.get(action.dest))
        if "positional" not in argument and action.dest in required:
            argument["required"] = True  # required through its group with --clear-NAME
        clear = clears.get(action.dest)
        if clear is not None and "positional" not in argument:
            argument["nullable"] = True
            argument["clear_flag"] = clear.option_strings[0]
        elif getattr(action.type, "__name__", "") == "json_value":
            argument["nullable"] = True  # takes JSON null as its value
        arguments.append(argument)
    return arguments


def describe_command(
    program: str,
    leaf: Leaf,
    *,
    api: Api | None = None,
    schema: bool = False,
    output: bool | None = None,
    pick: bool = False,
) -> dict[str, Any]:
    """Return the machine-readable description of one command.

    With ``schema`` and the API model, JSON arguments carry their JSON Schema, and
    so does the command's output unless ``output`` is false (it defaults to ``schema``).
    ``pick`` adds the keys ``--pick`` takes, so a caller need not fetch a result to learn them.
    """
    meta: Mapping[str, Any] = leaf.parser.get_default("meta") or {}
    arguments = command_arguments(leaf)
    extras = [
        action.option_strings[0]
        for action in leaf.parser._actions
        if action.dest in {"all", "max_items", "yes"}
    ]
    entry: dict[str, Any] = {
        "command": " ".join(leaf.words),
        "summary": leaf.help,
        "usage": plain_usage(leaf.parser),
        "read_only": bool(meta.get("read_only")),
        "destructive": bool(meta.get("destructive")),
        "paginated": bool(meta.get("paginated")),
        "arguments": arguments,
    }
    if meta.get("deprecated"):
        entry["deprecated"] = True
    if api is not None and returns_bytes(api, _operation(api, str(meta.get("operation")))):
        entry["returns_file"] = True
    if leaf.parser.description and leaf.parser.description != leaf.help:
        paragraphs = leaf.parser.description.split("\n\n")
        entry["description"] = "\n\n".join(" ".join(p.split()) for p in paragraphs)
    if extras:
        entry["options"] = extras
    if meta.get("shadows"):
        entry["shadowed_globals"] = ["--" + name for name in meta["shadows"]]
    if meta.get("requires_one_of"):
        entry["requires_one_of"] = [list(group) for group in meta["requires_one_of"]]
    operation = meta.get("operation")
    if pick and api is not None and operation:
        keys = pick_keys(api, str(operation))
        if keys:
            entry["pick_keys"] = keys[:MAX_PICK_KEYS]
        if len(keys) > MAX_PICK_KEYS:
            entry["pick_keys_left_out"] = len(keys) - MAX_PICK_KEYS
    if schema and api is not None and operation:
        sources = {
            flag: source for source, flag in (leaf.parser.get_default("flags") or {}).items()
        }
        for argument in arguments:
            source = sources.get(argument["flag"])
            if argument["type"] == "json" and source:
                found = _source_type(api, str(operation), source)
                if found is not None:
                    argument["schema"] = json_schema(
                        api, found, inputs=True, null=bool(argument.get("nullable"))
                    )
        if output is None or output:
            result = api.operation(str(operation)).result
            entry["output_schema"] = json_schema(api, result) if result is not None else None
            if entry["paginated"]:
                entry["output_note"] = (
                    "with --all the output is the list of items across pages, not this object"
                )
    del program
    return entry


def brief_command(leaf: Leaf) -> dict[str, Any]:
    """Return the short form of one command: its name, summary, and usage line."""
    meta: Mapping[str, Any] = leaf.parser.get_default("meta") or {}
    entry: dict[str, Any] = {
        "command": " ".join(leaf.words),
        "summary": leaf.help,
        "usage": plain_usage(leaf.parser),
    }
    traits = [
        name for name in ("read_only", "destructive", "paginated", "deprecated") if meta.get(name)
    ]
    if traits:
        entry["traits"] = traits
    return entry


BRIEF_GROUP_LIMIT = 150
"""Above this many commands, ``describe --brief`` lists groups instead of every command."""


def brief_groups(parser: argparse.ArgumentParser, found: Sequence[Leaf]) -> list[dict[str, Any]]:
    """Return each top-level group with its summary and command count."""
    action = subcommands(parser)
    helps = (
        {choice.dest: str(choice.help or "") for choice in action._choices_actions}
        if action is not None
        else {}
    )
    counts: dict[str, int] = {}
    for leaf in found:
        if len(leaf.words) > 1:
            counts[leaf.words[0]] = counts.get(leaf.words[0], 0) + 1
    return [
        {"group": name, "summary": helps.get(name, ""), "commands": count}
        for name, count in counts.items()
    ]


def command_paths(
    parser: argparse.ArgumentParser, shown: Sequence[Leaf], words: Sequence[str]
) -> list[tuple[str, ...]]:
    """Split ``words`` into the commands and groups they name, each as long as possible.

    ``tasks add projects list`` names two commands, so one call describes both. A word
    with spaces (``"tasks add"``) is a path of its own, which settles any doubt.
    """
    known = {leaf.words[:size] for leaf in shown for size in range(1, len(leaf.words) + 1)}
    known |= {leaf.words for leaf in leaves(parser, hidden=True)}
    longest = max(map(len, known), default=0)

    def paths_at(at: int) -> Iterator[tuple[int, tuple[str, ...]]]:
        """Yield each path that starts at ``at``, longest first, and where the next begins."""
        for size in range(min(longest, len(words) - at), 0, -1):
            part = words[at : at + size]
            path = tuple(" ".join(part).split())
            if path in known and (size == 1 or not any(" " in word for word in part)):
                yield at + size, path

    # From the end: the longest path at each word after which the rest can be split too.
    best: dict[int, tuple[int, tuple[str, ...]] | None] = {len(words): None}
    for at in range(len(words) - 1, -1, -1):
        fits = next((step for step in paths_at(at) if step[0] in best), None)
        if fits is not None:
            best[at] = fits
    if 0 not in best:
        # The word may belong to the group before it (``tasks lst``), so name both.
        reached: dict[int, tuple[str, ...]] = {0: ()}
        for at in range(len(words)):
            if at in reached:
                reached |= {end: path for end, path in paths_at(at) if end not in reached}
        at = max(reached)
        raise CodapactError(f"no command matches {' '.join((*reached[at], *words[at:]))!r}")
    found = []
    step = best[0]
    while step is not None:
        found.append(step[1])
        step = best[step[0]]
    return list(dict.fromkeys(found))


def describe(
    parser: argparse.ArgumentParser,
    words: Sequence[str],
    header: dict[str, Any],
    *,
    api: Api | None = None,
    brief: bool = False,
    schemas: bool = False,
) -> dict[str, Any] | list[dict[str, Any]]:
    """Describe every command, or the commands that ``words`` name.

    ``words`` holds one or more paths of commands or groups (see ``command_paths``).

    ``brief`` keeps only names, summaries, and usage lines; for the whole of a CLI
    with more than ``BRIEF_GROUP_LIMIT`` commands it lists groups and only the
    commands outside any group. A command named in full carries its JSON arguments'
    schemas. ``schemas`` adds those and the output JSON Schema to every command.
    """
    shown = list(leaves(parser))
    paths = command_paths(parser, shown, words)
    named = set(paths)
    found = shown
    if paths:
        # Naming one command describes it even when the active persona hides it (a hidden
        # group stays hidden: listing it would undo the persona).
        every = {leaf.words: leaf for leaf in leaves(parser, hidden=True)}
        under = [
            [leaf for leaf in shown if leaf.words[: len(path)] == path] or [every[path]]
            for path in paths
        ]
        found = list({leaf.words: leaf for group in under for leaf in group}.values())
    single = len(paths) == 1 and len(found) == 1 and found[0].words in named
    if brief and not paths and len(found) > BRIEF_GROUP_LIMIT:
        top = [brief_command(leaf) for leaf in found if len(leaf.words) == 1]
        return {**header, "groups": brief_groups(parser, found), "commands": top}
    if brief:
        commands = [brief_command(leaf) for leaf in found]
    else:
        commands = [
            describe_command(
                parser.prog,
                leaf,
                api=api,
                schema=schemas or leaf.words in named,
                output=schemas,
                pick=bool(paths),
            )
            for leaf in found
        ]
    if single:
        return commands[0]
    if paths:
        return commands
    return {**header, "commands": commands}


MAX_PICK_KEYS = 30
_ENVELOPE_KEYS = frozenset({"data", "items", "results", "values"})


def pick_keys(api: Api, operation: str) -> list[str]:
    """Return the keys of the record a caller asked for, as ``--pick`` takes them.

    Goes through envelopes as ``picking.levels`` goes through a response. Keys an envelope
    also has are left out, because ``--pick`` would take the envelope's. Where ``--pick``
    stays at an envelope (``{"status": ..., "data": {...}}``), the keys inside are paths.
    """
    shape = Shape.of_result(api, operation)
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


# ---------------------------------------------------------------- output schema


def source_member(api: Api, operation: str, source: str) -> Param | Field | None:
    """Return the param, or the record field, behind an argument source (``body.items``)."""
    head, *rest = source.split(".")
    found: Param | Field | None = next(
        (p for p in api.operation(operation).params if p.name == head), None
    )
    types = {definition.name: definition for definition in api.types}
    for part in rest:
        node = found.type if found is not None else None
        while isinstance(node, Nullable):
            node = node.inner
        record = types.get(node.name) if isinstance(node, Ref) else None
        found = (
            next((f for f in record.fields if f.name == part), None)
            if isinstance(record, Record)
            else None
        )
    return found


def _source_type(api: Api, operation: str, source: str) -> TypeExpr | None:
    """Return the model type behind an argument source path."""
    member = source_member(api, operation, source)
    return member.type if member is not None else None


_SCALARS: dict[ScalarKind, dict[str, Any]] = {
    ScalarKind.STRING: {"type": "string"},
    ScalarKind.INTEGER: {"type": "integer"},
    ScalarKind.FLOAT: {"type": "number"},
    ScalarKind.BOOLEAN: {"type": "boolean"},
    ScalarKind.BYTES: {"type": "string"},
    ScalarKind.DATE: {"type": "string", "format": "date"},
    ScalarKind.DATETIME: {"type": "string", "format": "date-time"},
    ScalarKind.ANY: {},
}
_LIMITS = {
    "minimum": "minimum",
    "maximum": "maximum",
    "min_length": "minLength",
    "max_length": "maxLength",
    "pattern": "pattern",
    "min_items": "minItems",
    "max_items": "maxItems",
}


def json_schema(
    api: Api, expr: TypeExpr, *, inputs: bool = False, null: bool = True
) -> dict[str, Any]:
    """Return a JSON Schema for values of ``expr`` as a generated CLI prints or takes them.

    Record members use the library's field names. Named definitions go under
    ``$defs`` so recursive types work. With ``inputs``, closed records forbid
    unknown members, as the encoder does; outputs stay open, as the decoder is.
    Without ``null``, the value itself may not be null (members still may).
    """
    types = {definition.name: definition for definition in api.types}
    defs: dict[str, Any] = {}

    def limits(found: dict[str, Any], constraints: Any) -> dict[str, Any]:
        for attribute, keyword in _LIMITS.items():
            value = getattr(constraints, attribute, None)
            if value is not None:
                found[keyword] = value
        return found

    def define(name: str) -> None:
        if name in defs or name not in types:
            return
        defs[name] = {}
        defs[name] = definition(types[name])

    def definition(found: TypeDef) -> dict[str, Any]:
        body: dict[str, Any]
        if isinstance(found, Record):
            body = {
                "type": "object",
                "properties": {f.name: field_schema(f) for f in found.fields},
            }
            required = [f.name for f in found.fields if f.required]
            if required:
                body["required"] = required
            groups = [
                {"anyOf": [{"required": [name]} for name in group]}
                for group in (found.requires_one_of if inputs else ())
            ]
            if groups:
                body.update(groups[0] if len(groups) == 1 else {"allOf": groups})
            if found.additional is not None:
                body["additionalProperties"] = convert(found.additional)
            elif inputs and found.closed:
                body["additionalProperties"] = False
        elif isinstance(found, Enum):
            body = {"enum": [value.value for value in found.values]}
        elif isinstance(found, Union):
            body = {"anyOf": [convert(variant.type) for variant in found.variants]}
        else:
            body = convert(found.target)
        if found.docs:
            body["description"] = found.docs
        return body

    def field_schema(member: Any) -> dict[str, Any]:
        body = convert(member.type)
        if member.docs and "$ref" not in body:
            body = {**body, "description": member.docs}
        if member.deprecated:
            body = {**body, "deprecated": True}
        return body

    def convert(node: TypeExpr) -> dict[str, Any]:
        if isinstance(node, Primitive):
            body = dict(_SCALARS[node.scalar])
            if node.format and "format" not in body:
                body["format"] = node.format
            return limits(body, node.constraints)
        if isinstance(node, Ref):
            define(node.name)
            return {"$ref": f"#/$defs/{node.name}"}
        if isinstance(node, ListOf):
            return limits({"type": "array", "items": convert(node.item)}, node.constraints)
        if isinstance(node, MapOf):
            return {"type": "object", "additionalProperties": convert(node.value)}
        if isinstance(node, Nullable):
            return {"anyOf": [convert(node.inner), {"type": "null"}]}
        return {"const": node.value}

    root = convert(expr)
    if not null:
        root = {**root, "not": {"type": "null"}}
    if defs:
        root = {**root, "$defs": defs}
    return {"$schema": "https://json-schema.org/draft/2020-12/schema", **root}


# ---------------------------------------------------------------- completion


def complete(parser: argparse.ArgumentParser, words: Sequence[str]) -> list[str]:
    """Return completion candidates for the last word of ``words`` (may be empty)."""
    *done, current = list(words) or [""]
    if current == '""':  # an empty word as legacy PowerShell argument passing sends it
        current = ""
    here = parser
    globals_ = dict(parser._option_string_actions)
    expecting: argparse.Action | None = None
    for word in done:
        if expecting is not None:
            expecting = None
            continue
        if word.startswith("-"):
            name = word.split("=", 1)[0]
            action = here._option_string_actions.get(name) or globals_.get(name)
            if action is not None and action.nargs != 0 and "=" not in word:
                expecting = action
            continue
        sub = subcommands(here)
        if sub is not None and word in sub.choices:
            here = sub.choices[word]
    if expecting is not None:
        candidates = [str(c) for c in expecting.choices or ()]
    elif current.startswith("-"):
        candidates = [
            option
            for option, action in here._option_string_actions.items()
            if action.help != argparse.SUPPRESS or option.startswith("--")
        ]
    else:
        sub = subcommands(here)
        candidates = list(set(sub.choices) - hidden_names(sub)) if sub is not None else []
    return sorted({c for c in candidates if c.startswith(current)})


def completion_script(program: str, shell: str) -> str:
    """Return the completion script for ``shell``; it calls ``program __complete``."""
    func = "_" + "".join(c if c.isalnum() else "_" for c in program) + "_complete"
    if shell == "bash":
        return (
            f"# bash completion for {program}; add to ~/.bashrc:\n"
            f'#   eval "$({program} completion bash)"\n'
            f"{func}() {{\n"
            "    local IFS=$'\\n'\n"
            f"    COMPREPLY=($({program} __complete "
            '"${COMP_WORDS[@]:1:$COMP_CWORD}" 2>/dev/null))\n'
            "}\n"
            f"complete -o default -F {func} {program}\n"
        )
    if shell == "zsh":
        return (
            f"#compdef {program}\n"
            f"# zsh completion for {program}; add to ~/.zshrc:\n"
            f'#   eval "$({program} completion zsh)"\n'
            f"{func}() {{\n"
            "    local -a candidates\n"
            f'    candidates=("${{(@f)$({program} __complete '
            '"${(@)words[2,CURRENT]}" 2>/dev/null)}")\n'
            "    compadd -a candidates\n"
            "}\n"
            f"compdef {func} {program}\n"
        )
    if shell == "fish":
        return (
            f"# fish completion for {program}; save as ~/.config/fish/completions/{program}.fish\n"
            f"complete -c {program} -f -a "
            f"'({program} __complete (commandline -opc)[2..-1] (commandline -ct) 2>/dev/null)'\n"
        )
    return (
        f"# PowerShell completion for {program}; add to $PROFILE:\n"
        f"#   {program} completion powershell | Out-String | Invoke-Expression\n"
        f"Register-ArgumentCompleter -Native -CommandName {program} -ScriptBlock {{\n"
        "    param($wordToComplete, $commandAst, $cursorPosition)\n"
        "    $words = @($commandAst.CommandElements | Select-Object -Skip 1 | "
        "ForEach-Object { $_.ToString() })\n"
        "    if ($wordToComplete -eq '') {\n"
        "        # PowerShell 7.3+ passes '' as an empty argument; older versions drop it.\n"
        "        $legacy = $PSNativeCommandArgumentPassing -in @($null, 'Legacy')\n"
        "        $words += $(if ($legacy) { '\"\"' } else { '' })\n"
        "    }\n"
        f"    & {program} __complete @words 2>$null | ForEach-Object {{\n"
        "        [System.Management.Automation.CompletionResult]::new("
        "$_, $_, 'ParameterValue', $_)\n"
        "    }\n"
        "}\n"
    )


# ---------------------------------------------------------------- doctor


@dataclass(frozen=True, slots=True)
class Check:
    """One doctor finding."""

    check: str
    status: str
    detail: str
    code: int | None = None
    """Exit code for a failure, when the check's name alone does not decide it."""
    fix: str = ""
    """How to fix a failure; printed in full under the table, where cells are cut short."""

    def as_dict(self) -> dict[str, str]:
        """Return the JSON form."""
        found = {"check": self.check, "status": self.status, "detail": self.detail}
        return found | ({"fix": self.fix} if self.fix else {})


def _mask(url: str) -> str:
    """Hide user information in a URL; raise ``ValueError`` when it cannot be parsed."""
    scheme_less = "://" not in url
    parts = urlsplit(f"//{url}" if scheme_less else url)
    host, port = parts.hostname or "", parts.port
    if parts.username is None and parts.password is None:
        return url
    netloc = f"***@{host}" + (f":{port}" if port else "")
    masked = urlunsplit(parts._replace(netloc=netloc))
    return masked.removeprefix("//") if scheme_less else masked


def _proxy_check(proxy: str) -> Check:
    try:
        return Check("proxy", "info", f"via {_mask(proxy)} (from environment)")
    except ValueError:
        return Check("proxy", "fail", "proxy address in the environment is malformed")


def auth_required(api: Api) -> str | None:
    """Say which commands need credentials: ``every command``, ``some commands``, or None."""
    if not api.auth_schemes or not api.operations:
        return None
    anonymous = [op.auth.anonymous_allowed for op in api.operations]
    if not any(anonymous):
        return "every command"
    return None if all(anonymous) else "some commands"


def doctor_exit_code(checks: Sequence[Check]) -> int:
    """Map failed checks to the CLI exit codes: 3 credentials, 4 network, 1 anything else."""
    names = {"credentials": 3, "login": 3, "connectivity": 4}
    codes = {c.code or names.get(c.check.split(":")[0], 1) for c in checks if c.status == "fail"}
    if not codes:
        return 0
    return 1 if 1 in codes else (3 if 3 in codes else 4)


# Words that name the signed-in identity, best first (``GET /user``, ``/myself``, ``viewer``).
_IDENTITY_WORDS = (
    "whoami",
    "me",
    "myself",
    "self",
    "currentuser",
    "viewer",
    "user",
    "identity",
    "current",
    "profile",
    "account",
)
# Of those, the words only a route about the caller uses: ``/subscriptions/current`` and
# ``/account`` rank as probes but never name the caller.
_CALLER_WORDS = frozenset(_IDENTITY_WORDS[:8])
# Response keys that name who signed in, best first.
_IDENTITY_KEYS = (
    "email",
    "emailAddress",
    "email_address",
    "login",
    "username",
    "userName",
    "user_name",
    "displayName",
    "display_name",
    "name",
    "accountId",
    "account_id",
    "id",
)


def _words(text: str) -> list[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    return [w for w in re.split(r"[^0-9a-z]+", spaced.lower()) if w]


# Wrappers a response may put the caller's record under (``{"data": {"user": {...}}}``).
_IDENTITY_WRAPPERS = (
    "data",
    "result",
    "user",
    "me",
    "myself",
    "viewer",
    "currentUser",
    "current_user",
    "account",
    "profile",
)


def _runs_bare(operation: Operation) -> bool:
    return all(not p.required or p.default is not None for p in operation.params)


def _identity_rank(operation: Operation) -> int:
    """Rank how surely ``operation`` is about the caller: lower is surer, ``-1`` is not.

    A confirmed caller route (:func:`_about_caller`) beats any loose word match.
    """
    if _about_caller(operation):
        return 0
    http = operation.binding(HttpBinding)
    segments = [s for s in (http.path.split("/") if http else []) if s]
    last = _words(segments[-1]) if segments and not segments[-1].startswith("{") else []
    named = _words(operation.name)
    count = len(_IDENTITY_WORDS)
    ranks = [1 + i for i, word in enumerate(_IDENTITY_WORDS) if word in last]
    ranks += [1 + count + i for i, word in enumerate(_IDENTITY_WORDS) if word in named]
    return min(ranks, default=-1)


# Verbs an operation name may start with before naming what it reads.
_READ_VERBS = frozenset({"get", "read", "fetch", "show", "query", "describe", "retrieve"})


def _about_caller(operation: Operation) -> bool:
    """Whether the response is the caller's own record (``GET /user``, ``/user/current``).

    Over HTTP the whole last path segment must be a caller word (``/featured-user`` and
    ``/me/subscription`` are not); otherwise the whole name, less a read verb (``viewer``,
    ``get_myself``, not ``get_featured_user``).
    """
    http = operation.binding(HttpBinding)
    if http is None:
        named = _words(operation.name)
        while named and named[0] in _READ_VERBS:
            named = named[1:]
        return "".join(named) in _CALLER_WORDS
    segments = [s for s in http.path.split("/") if s]
    if not segments or segments[-1].startswith("{"):
        return False  # "/users/{user}" reads whichever user the argument names
    last = "".join(_words(segments[-1]))
    if last in _CALLER_WORDS:
        return True
    # "/user/current", "/users/me/current": the current record of a caller collection.
    parent = "".join(_words(segments[-2])) if len(segments) > 1 else ""
    return last == "current" and parent in _CALLER_WORDS | {"users"}


def login_check_operation(api: Api, scheme: str) -> str | None:
    """Pick the operation ``doctor`` calls to prove ``scheme``'s credential works.

    It must be a query (over HTTP, a ``GET``) that runs without arguments, refuses
    anonymous callers, and accepts ``scheme`` on its own. Operations about the signed-in
    identity (``GET /user``, ``/myself``, ``viewer``) come first, then the shortest path.
    """
    ranked: list[tuple[int, int, int, str]] = []
    for operation in api.operations:
        if (
            operation.kind is not OperationKind.QUERY
            or operation.auth.anonymous_allowed
            or (scheme,) not in operation.auth.alternatives
            or not _runs_bare(operation)
        ):
            continue
        http = operation.binding(HttpBinding)
        if http is not None and http.method.upper() != "GET":
            continue
        rank = _identity_rank(operation)
        depth = len([s for s in http.path.split("/") if s]) if http else 0
        ranked.append((rank if rank >= 0 else 99, depth, len(operation.name), operation.name))
    return min(ranked)[3] if ranked else None


def identity(result: Any, depth: int = 0) -> str | None:
    """Find who signed in from a response (``data.user.id``, ``emailAddress``, ``login``).

    Only the top level and caller wrappers (``data``, ``user``, ``viewer``, ...) are read,
    so an owner or author nested in the record is never taken for the caller.
    """
    if not isinstance(result, Mapping) or depth > 3:
        return None
    for key in _IDENTITY_KEYS:
        value = result.get(key)
        if isinstance(value, (str, int)) and not isinstance(value, bool) and str(value):
            text = str(value)
            return f"{key} {text[:60]}{'...' if len(text) > 60 else ''}"
    for key in _IDENTITY_WRAPPERS:
        found = identity(result.get(key), depth + 1)
        if found:
            return found
    return None


def _operation(api: Api, name: str) -> Operation | None:
    return next((op for op in api.operations if op.name == name), None)


def _operation_label(operation: Operation | None, name: str) -> str:
    if operation is None or operation.binding(CustomBinding) is not None:
        return name  # a custom protocol handler, not the modeled HTTP route, sends it
    http = operation.binding(HttpBinding)
    return f"{http.method.upper()} {http.path}" if http is not None else name


@dataclass(frozen=True, slots=True)
class _Where:
    """Where a credential came from: its source label and the profile in use."""

    source: str
    profile: str


@dataclass(frozen=True, slots=True)
class Doctor:
    """Inputs the doctor needs; ``settings`` resolves client options and their sources."""

    program: str
    version: str
    env_prefix: str
    env: Mapping[str, str]
    load_model: Callable[[], Api]
    settings: Callable[[], tuple[dict[str, Any], dict[str, str]]]
    config_status: Callable[[], Check]
    send: Callable[[SafeHttpClient, HttpRequest], Any] | None = None
    dry_run: bool = False
    """``--dry-run``: nothing that sends a credential runs."""
    sessions: Mapping[str, str | None] | None = None
    """Scheme name to the operation that proves its credential works (``cli.auth.*.check``).

    ``None`` turns the check off; a scheme left out gets :func:`login_check_operation`.
    """
    call: Callable[[str, str], Any] | None = None
    """Call an operation by name, without arguments, sending only the named scheme."""
    server_fix: Callable[[RefusedServer], str] | None = None
    """Say how to accept a server whose certificate or private address was refused."""

    def run(self, *, offline: bool) -> list[Check]:
        """Run every check; network checks are skipped when ``offline``."""
        python = platform.python_version()
        checks = [
            Check(
                "cli",
                "ok",
                f"{self.program} {self.version} (codapact {__version__}, Python {python})",
            ),
        ]
        api = self.load_model()
        checks.append(Check("api", "info", f"{api.name} {api.version}".strip()))
        config = self.config_status()
        checks.append(config)
        try:
            options, sources = self.settings()
        except CodapactError as error:
            # An auth plugin may already have met a server that was refused.
            code = 4 if isinstance(error, RefusedServer) else None
            fix = self._trust_fix(error)
            checks.append(Check("settings", "fail", str(error), code=code, fix=fix))
            return checks
        base_url = options.get("base_url") or (api.servers[0].url if api.servers else "")
        base_ok = self._base_url(checks, base_url, sources.get("base_url", "contract"), options)
        if api.auth_schemes and sources.get("profile"):
            checks.append(Check("profile", "info", sources["profile"]))
        credentials = self._credentials(api, options.get("auth"))
        checks.extend(credentials)
        scheme = urlsplit(base_url).scheme if base_ok else ""
        proxy = urllib.request.getproxies_environment().get(scheme) if scheme else None
        if proxy:
            checks.append(_proxy_check(proxy))
        if options.get("insecure"):
            source = sources.get("insecure", "default")
            checks.append(Check("certificates", "warn", f"not validated (from {source})"))
        mode = options.get("response_validation", "warn")
        source = sources.get("response_validation", "default")
        checks.append(Check("response validation", "info", f"{mode} (from {source})"))
        limit = options.get("max_response_bytes")
        if limit:
            source = sources.get("max_response_bytes", "default")
            checks.append(Check("response limit", "info", f"{limit} bytes (from {source})"))
        usable = [
            c.check.removeprefix("credentials: ")
            for c in credentials
            if c.status == "ok" and c.check.startswith("credentials: ")
        ]
        connect = None
        if offline:
            checks.append(Check("connectivity", "skip", "skipped (--offline)"))
        elif base_ok:
            connect = self._connect(base_url, options)
            checks.append(connect)
        if self.call is not None and (offline or base_ok):
            reason = None
            if offline:
                reason = "skipped (--offline)"
            elif self.dry_run:
                reason = "skipped (--dry-run sends no credentials)"
            elif connect is not None and connect.status == "fail":
                reason = "skipped (API unreachable)"
            origins = {
                # "from environment (YNAB_BEARER) (bearer)": the source, without the kind.
                c.check.removeprefix("credentials: "): c.detail.removeprefix("from ").rsplit(
                    " (", 1
                )[0]
                for c in credentials
            }
            profile = (sources.get("profile") or "default").split()[0]
            for scheme in usable:
                where = _Where(origins.get(scheme, ""), profile)
                checks.append(self._login(api, scheme, self.call, reason, where))
        return checks

    def check_login(
        self, api: Api, scheme: str, source: str, profile: str, skipped: str | None
    ) -> Check:
        """Check one login alone, unless ``skipped`` says why not; ``source`` names its origin.

        A failure without a ``code`` means that the server refused the credential.
        """
        if self.call is None:
            return Check(f"login: {scheme}", "skip", "not checked")
        return self._login(api, scheme, self.call, skipped, _Where(source, profile))

    def _login(
        self,
        api: Api,
        scheme: str,
        call: Callable[[str, str], Any],
        skipped: str | None,
        where_from: _Where,
    ) -> Check:
        """Make an authenticated call: proves the server accepts the credential."""
        label = f"login: {scheme}"
        sessions = self.sessions or {}
        if scheme in sessions and sessions[scheme] is None:
            return Check(label, "skip", f"not checked (cli.auth.{scheme}.check is off)")
        name = sessions.get(scheme) or login_check_operation(api, scheme)
        if name is None:
            return Check(
                label,
                "warn",
                "not verified: no read-only command runs with just this credential; "
                f"name one in cli.auth.{scheme}.check",
            )
        if skipped:
            return Check(label, "skip", skipped)
        operation = _operation(api, name)
        problem = login_check_problem(operation, scheme) if operation is not None else None
        if problem:
            # Checked again here: CLIs generated before the generator refused these still run.
            return Check(label, "fail", f"cli.auth.{scheme}.check: {name} {problem}", code=1)
        chosen = scheme in sessions
        where = _operation_label(operation, name)
        fix = self._relogin(api, scheme, where_from)
        try:
            result = call(name, scheme)
        except AuthError as error:
            if error.upstream:
                return Check(label, "fail", f"not verified: {where}: {error}", code=1)
            return Check(label, "fail", f"{where}: {error}", fix=fix)
        except ApiError as error:
            # Only the status: a redirect target can carry a query-string credential.
            status = f"HTTP {error.status}"
            if error.status == 403 and not chosen:
                # A probe doctor picked may need rights this credential lacks; 403 alone
                # does not say the credential is invalid.
                return Check(
                    label,
                    "fail",
                    f"not verified: {where} refused access ({status}); name a check "
                    f"every credential may call in cli.auth.{scheme}.check",
                    code=1,
                )
            if 300 <= error.status < 400 and not chosen:
                # A picked probe may just redirect to a canonical or download URL.
                return Check(label, "fail", f"not verified: {where} redirected ({status})", code=1)
            if error.status in (401, 403) or 300 <= error.status < 400:
                return Check(label, "fail", f"rejected by {where} ({status})", fix=fix)
            return Check(label, "fail", f"not verified: {where} ({status})", code=1)
        except ResponseTooLargeError as error:
            # The server answered; the answer was just too big to read.
            return Check(label, "fail", f"not verified: {where}: {error}", code=1)
        except TransportError as error:
            detail = f"not verified: {where}: {error}"
            return Check(label, "fail", detail, code=4, fix=self._trust_fix(error))
        except GraphQLResponseError:
            # Like the HTTP status alone above: the server's text could repeat the credential.
            return Check(label, "fail", f"not verified: {where} returned an error", code=1)
        except CodapactError as error:
            return Check(label, "fail", f"not verified: {where}: {error}", code=1)
        # Name the caller only when the call is about the caller (GET /user, /myself).
        who = identity(result) if operation is not None and _about_caller(operation) else None
        return Check(label, "ok", f"accepted by {where}" + (f" as {who}" if who else ""))

    def _relogin(self, api: Api, scheme: str, where_from: _Where) -> str:
        """Say how to replace the refused credential, where it actually comes from."""
        source = where_from.source
        password = re.fullmatch(r"saved username .+ with (\w+)", source)
        if password:
            return f"replace {password.group(1)} in the environment"
        if source.startswith(("saved", "browser session")) or not source:
            flags = f" --scheme {scheme}" if len(api.auth_schemes) > 1 else ""
            # Always name the profile: another one may be the active default.
            flags += f" --profile {where_from.profile}"
            return f"sign in again: {self.program} auth login{flags}"
        kind = next((s.kind for s in api.auth_schemes if s.name == scheme), None)
        variable = re.fullmatch(r"environment \((\w+)\)", source)
        if kind is AuthKind.BASIC and variable:
            name = variable.group(1)
            return f"replace {name}_USERNAME and {name}_PASSWORD in the environment"
        return f"replace the credential from {source}"

    def _base_url(
        self, checks: list[Check], url: str, source: str, options: Mapping[str, Any]
    ) -> bool:
        if not url:
            hint = f"pass --base-url or set {self.env_prefix}_BASE_URL"
            checks.append(Check("base url", "fail", f"not set and the contract has none; {hint}"))
            return False
        try:
            parts = validate_url(url)
        except CodapactError as error:
            checks.append(Check("base url", "fail", f"{url}: {error}"))
            return False
        if parts.scheme == "http" and not options.get("allow_private"):
            private: PrivateAccess | None = options.get("private_access")
            server = server_url(parts)
            try:
                applies = SafeHttpClient().permission_applies(url)
            except ConfigError:  # an unusable proxy, which the connection reports
                applies = True
            if private is None or not applies or not private.allows(server):
                hint = f"--allow-private or {self.env_prefix}_ALLOW_PRIVATE=1"
                detail = f"{url} is plain HTTP; needs {hint}"
                fix = ""
                if applies:
                    fix = self._trust_fix(PrivateAddressError(detail, server, (), plaintext=True))
                checks.append(Check("base url", "fail", detail, fix=fix))
                return False
        checks.append(Check("base url", "ok", f"{url} (from {source})"))
        return True

    def _credentials(self, api: Api, chain: Any = None) -> list[Check]:
        if not api.auth_schemes:
            return [Check("credentials", "info", "the contract declares no credentials")]
        if not isinstance(chain, ChainAuth):
            chain = ChainAuth((EnvAuth(self.env_prefix, self.env),))
        sources = {scheme.name: describe_source(chain, scheme) for scheme in api.auth_schemes}
        # Missing credentials only fail when nothing can run without them.
        blocking = auth_required(api) == "every command" and all(
            source is None for source in sources.values()
        )
        found = []
        for scheme in api.auth_schemes:
            source = sources[scheme.name]
            label = f"credentials: {scheme.name}"
            if source is None:
                hint = chain.hint(scheme) or "not configured"
                status = "fail" if blocking else "warn"
                found.append(Check(label, status, f"missing ({scheme.kind.value}); {hint}"))
            elif source.startswith("error"):
                found.append(Check(label, "fail", f"{source} ({scheme.kind.value})"))
            else:
                found.append(Check(label, "ok", f"from {source} ({scheme.kind.value})"))
        return found

    def _trust_fix(self, error: CodapactError) -> str:
        if isinstance(error, RefusedServer) and self.server_fix is not None:
            return self.server_fix(error)
        return ""

    def _connect(self, url: str, options: Mapping[str, Any]) -> Check:
        try:
            client = SafeHttpClient(
                allow_private=bool(options.get("allow_private")),
                timeout=float(options.get("timeout") or 10.0),
                insecure=bool(options.get("insecure")),
                trust=options.get("trust"),
                private=options.get("private_access"),
            )
            started = time.monotonic()
            send = self.send or (lambda c, r: c.send(r))
            response = send(client, HttpRequest("GET", url, {"Accept": "*/*"}))
        except ResponseTooLargeError:
            # The server answered; only the body was too big to read.
            return Check("connectivity", "ok", f"reached {url}: response exceeds the size limit")
        except CodapactError as error:
            fix = self._trust_fix(error)
            return Check("connectivity", "fail", f"{url}: {error}", fix=fix)
        elapsed = (time.monotonic() - started) * 1000
        detail = f"reached {url}: HTTP {response.status} in {elapsed:.0f} ms"
        location = response.header("Location") if 300 <= response.status < 400 else None
        if location:
            # A redirect proves the server answers; API calls are not redirected.
            detail += f", redirects to {location} (not followed)"
        return Check("connectivity", "ok", detail)
