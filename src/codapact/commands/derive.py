"""Derive the CLI command tree from the library surface.

Mapping rules:

| Library element            | CLI element                          |
| -------------------------- | ------------------------------------ |
| namespace                  | command group                        |
| method                     | command                              |
| required path param        | positional ``VALUE`` (or ``--flag``) |
| scalar argument            | ``--flag VALUE``                     |
| boolean argument           | ``--flag`` / ``--no-flag``           |
| nullable argument          | also ``--clear-flag`` (sends null)   |
| enum argument              | ``--flag {choices}``                 |
| list of scalars or enums   | repeated ``--flag``                  |
| record, union, map, any    | ``--flag JSON`` or ``--flag @file``  |
| paginated method           | adds ``--all`` at render time        |
"""

from __future__ import annotations

import re
from dataclasses import replace

from codapact.commands.model import Arg, ArgKind, Command, CommandTree, Group
from codapact.core.diagnostics import Diagnostics
from codapact.core.naming import Name
from codapact.model.api import Api, HttpBinding, Operation, ParamLocation
from codapact.model.rewrite import sends_null, unwrap
from codapact.model.types import (
    Alias,
    Enum,
    ListOf,
    Nullable,
    Primitive,
    Record,
    Ref,
    ScalarKind,
    TypeExpr,
)
from codapact.surface.derive import merged_names
from codapact.surface.model import Method, Namespace, Surface

GLOBAL_FLAGS = frozenset(
    {
        "output",
        "extract",
        "pick",
        "dry-run",
        "verbose",
        "error-format",
        "base-url",
        "timeout",
        "profile",
        "config",
        "allow-private",
        "insecure",
        "response-validation",
        "read-only",
        "slim",
        "save",
    }
)
"""Global options an API parameter may shadow on its own command.

The parameter keeps ``--name``; the global option is then given before the command
name (see ``CliRuntime.add_global_options``).
"""
PAGING_FLAGS = frozenset({"all", "max-items"})
RESERVED_FLAGS = frozenset({"help"})
"""Flags no parameter may take on any command; such parameters become ``--arg-name``."""
DESTRUCTIVE_VERBS = frozenset({"delete", "remove", "destroy", "purge"})


def derive_commands(
    api: Api,
    surface: Surface,
    *,
    program: str | None = None,
    env_prefix: str | None = None,
    diagnostics: Diagnostics | None = None,
    reserved: frozenset[str] = frozenset(),
) -> CommandTree:
    """Build the command tree for ``surface``; ``api`` resolves type references only.

    Environment variables are named ``<env_prefix>_*``; the default is the program
    name in upper snake case. ``reserved`` names more global flags (kebab case) that an
    operation's own flags must not take, such as ``persona`` when personas are defined.
    """
    diagnostics = diagnostics if diagnostics is not None else Diagnostics()
    name = Name.parse(program) if program else surface.name
    taken = RESERVED_FLAGS | reserved
    return CommandTree(
        name, _group(api, surface.root, (), diagnostics, taken), env_prefix or name.screaming
    )


def _group(
    api: Api,
    namespace: Namespace,
    path: tuple[Name, ...],
    diagnostics: Diagnostics,
    taken: frozenset[str],
) -> Group:
    here = path + ((namespace.name,) if namespace.name is not None else ())
    commands = tuple(
        _command(api, method, here, diagnostics, taken) for method in namespace.methods
    )
    groups = tuple(_group(api, child, here, diagnostics, taken) for child in namespace.children)
    return Group(namespace.name, commands, groups)


def _command(
    api: Api,
    method: Method,
    path: tuple[Name, ...],
    diagnostics: Diagnostics,
    taken: frozenset[str] = RESERVED_FLAGS,
) -> Command:
    args = []
    destructive = _destructive(api, method)
    blocked = set(taken)
    if method.paging is not None:
        blocked |= PAGING_FLAGS
    if destructive:
        blocked.add("yes")
    used: set[str] = set()
    shadows: list[str] = []
    positions = _path_positions(api, method)
    operation = api.operation(method.operation)
    natural = {param.name.kebab for param in method.params}
    for param in method.params:
        flag = param.name
        kind, scalar, choices = classify(api, param.type)
        negated = kind is ArgKind.FLAG  # --flag also brings --no-flag
        nullable = _takes_null(api, operation, param.source.param, param.type)
        position = (
            positions.get(param.source.param)
            if param.required
            and param.default is None
            and param.source.field is None
            and kind in (ArgKind.SCALAR, ArgKind.ENUM)
            else None
        )
        while (
            flag.kebab in blocked
            or flag.kebab in used
            or (negated and f"no-{flag.kebab}" in used | blocked)
        ):
            flag = Name(("arg",) + flag.words)
        used.add(flag.kebab)
        if negated:
            used.add(f"no-{flag.kebab}")
        # --flag also brings --clear-flag where the request can carry an explicit null.
        # The clear flag is extra: it never renames a parameter's flag or moves a
        # positional, and is left out where any parameter's own name already takes it.
        clear = Name(("clear",) + flag.words)
        cleared = (
            nullable
            and position is None
            and not _any(api, param.type)
            and clear.kebab not in used | blocked
            # nor would it take over a parameter's flag or an abbreviation of one
            and not any(name.startswith(clear.kebab) for name in natural)
        )
        if cleared:
            used.add(clear.kebab)
        if flag.kebab in GLOBAL_FLAGS:
            shadows.append(flag.kebab)
        args.append(
            Arg(
                flag,
                param.name,
                kind,
                param.type,
                required=param.required,
                scalar=scalar,
                choices=choices,
                docs=param.docs,
                default=param.default,
                format=_format(api, param.type),
                source=tuple(
                    part
                    for part in (param.source.param, param.source.field, param.source.subfield)
                    if part is not None
                ),
                positional=position,
                clear=clear if cleared else None,
                nullable=nullable,
            )
        )
    spellings = _wire_flags(api, operation, args)
    args = [replace(a, docs=_name_flags(a.docs, spellings)) for a in args]
    return Command(
        method.name,
        path + (method.name,),
        tuple(args),
        summary=method.summary or method.docs.split("\n", 1)[0],
        docs=_name_flags(method.docs, spellings),
        read_only=method.read_only,
        paginated=method.paging is not None,
        deprecated=method.deprecated,
        destructive=destructive,
        operation=method.operation,
        requires_one_of=_one_of(api, method, args),
        shadows=tuple(sorted(shadows)),
    )


def _takes_null(api: Api, operation: Operation, param: str, expr: TypeExpr) -> bool:
    """Whether the argument may be given null: the request sends it (``sends_null``).

    The parameter pagination advances is excluded: paging reads null as "first page".
    """
    if operation.pagination is not None and operation.pagination.param == param:
        return False
    return sends_null(api, operation, param, expr)


def _any(api: Api, expr: TypeExpr) -> bool:
    """Whether ``expr`` is the ``any`` scalar, whose JSON option already takes ``null``."""
    resolved = unwrap(api, expr)
    return isinstance(resolved, Primitive) and resolved.scalar is ScalarKind.ANY


def _wire_flags(api: Api, operation: Operation, args: list[Arg]) -> dict[str, str]:
    """Map the API's names to this command's flags, where the two are spelled differently."""
    binding = operation.binding(HttpBinding)
    wire = {p.param: p.wire_name for p in binding.params} if binding is not None else {}
    found: dict[str, set[str]] = {}
    for arg in args:
        flag = "--" + arg.flag.kebab
        if len(arg.source) == 1:
            names = {arg.source[0], wire.get(arg.source[0], arg.source[0])}
        else:
            names = _field_names(api, operation, arg.source)
        for name in names:
            found.setdefault(name, set()).add(flag)
    return {
        name: flag
        for name, flags in found.items()
        for flag in flags
        if len(flags) == 1 and flag != "--" + name
    }


def _field_names(api: Api, operation: Operation, source: tuple[str, ...]) -> set[str]:
    """Return the names of the record field at ``source``: in the library and on the wire."""
    expr = next((p.type for p in operation.params if p.name == source[0]), None)
    names: set[str] = set()
    for part in source[1:]:  # the surface made the source from these very fields
        record = _record(api, expr) if expr is not None else None
        fields = record.fields if record is not None else ()
        found = [f for f in fields if f.name == part]
        names = {name for f in found for name in (f.name, f.wire)}
        expr = found[0].type if found else None
    return names


def _record(api: Api, expr: TypeExpr) -> Record | None:
    """Return the record ``expr`` refers to, through aliases and nullables."""
    resolved = unwrap(api, expr)
    found = api.type(resolved.name) if isinstance(resolved, Ref) else None
    return found if isinstance(found, Record) else None


def _name_flags(docs: str, flags: dict[str, str]) -> str:
    """Add the flag after the API name of an argument: `` `projectId` (--project-id)``.

    The API's name stays, because the text may mean it as a value, such as a sort key.
    """
    named: set[str] = set()

    def add(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in flags or name in named:
            return match.group(0)
        named.add(name)
        return f"{match.group(0)} ({flags[name]})"

    return re.sub(r"(?<!`)`([^`\s]+)`(?!`)", add, docs)


def _one_of(api: Api, method: Method, args: list[Arg]) -> tuple[tuple[str, ...], ...]:
    """Return option groups a required parameter needs at least one member of.

    They are the groups its contract declares, or else, when none of its fields is
    required, all of them: the parameter itself has to be sent.
    """
    groups: list[tuple[str, ...]] = []
    for param in api.operation(method.operation).params:
        members = [a for a in args if len(a.source) > 1 and a.source[0] == param.name]
        if not param.required or not members:
            continue
        # The members are fields of one record: the parameter, or the one it wraps.
        record = _record(api, param.type)
        for part in members[0].source[1:-1]:
            held = [f.type for f in record.fields if f.name == part] if record is not None else []
            record = _record(api, held[0]) if held else None
        declared = record.requires_one_of if record is not None else ()
        groups += [
            tuple("--" + a.flag.kebab for a in members if a.source[-1] in names)
            for names in declared
        ]
        if not declared and not any(a.required for a in members):
            groups.append(tuple("--" + a.flag.kebab for a in members))
    return tuple(groups)


def _path_positions(api: Api, method: Method) -> dict[str, int]:
    """Map path-param names to their order in the URL template."""
    binding = api.operation(method.operation).binding(HttpBinding)
    if binding is None:
        return {}
    found = [
        (binding.path.find("{" + p.wire_name + "}"), p.param)
        for p in binding.params
        if p.location is ParamLocation.PATH
    ]
    return {param: index for index, (_, param) in enumerate(sorted(found))}


def _destructive(api: Api, method: Method) -> bool:
    """Whether a command deletes data: an HTTP DELETE or a delete-like verb."""
    if method.read_only:
        return False
    try:
        operation = api.operation(method.operation)
    except KeyError:
        operation = None
    binding = operation.binding(HttpBinding) if operation is not None else None
    if binding is not None and binding.method.upper() == "DELETE":
        return True
    # A merge puts the source's name first (``jira_delete_user``): judge the original.
    name = merged_names(api).get(method.operation, method.operation)
    return name.split("_", 1)[0] in DESTRUCTIVE_VERBS


def _format(api: Api, expr: TypeExpr) -> str | None:
    resolved = _resolve(api, expr)
    if isinstance(resolved, Primitive) and resolved.scalar in (
        ScalarKind.DATE,
        ScalarKind.DATETIME,
    ):
        return resolved.scalar.value
    return None


def _resolve(api: Api, expr: TypeExpr) -> TypeExpr | Enum | None:
    seen: set[str] = set()
    while True:
        if isinstance(expr, Nullable):
            expr = expr.inner
            continue
        if isinstance(expr, Ref) and expr.name not in seen:
            seen.add(expr.name)
            definition = api.type(expr.name)
            if isinstance(definition, Alias):
                expr = definition.target
                continue
            if isinstance(definition, Enum):
                return definition
            return None
        return expr


def classify(api: Api, expr: TypeExpr) -> tuple[ArgKind, ScalarKind | None, tuple[str, ...]]:
    """Return how an argument of type ``expr`` is parsed on the command line."""
    resolved = _resolve(api, expr)
    if isinstance(resolved, Enum):
        return ArgKind.ENUM, None, tuple(str(v.value) for v in resolved.values)
    if isinstance(resolved, Primitive):
        if resolved.scalar is ScalarKind.BOOLEAN:
            return ArgKind.FLAG, ScalarKind.BOOLEAN, ()
        if resolved.scalar is not ScalarKind.ANY:
            return ArgKind.SCALAR, resolved.scalar, ()
    if isinstance(resolved, ListOf):
        item = _resolve(api, resolved.item)
        if isinstance(item, Enum):
            return ArgKind.REPEATED, None, tuple(str(v.value) for v in item.values)
        if isinstance(item, Primitive) and item.scalar not in (ScalarKind.ANY, ScalarKind.BOOLEAN):
            return ArgKind.REPEATED, item.scalar, ()
    return ArgKind.JSON, None, ()
