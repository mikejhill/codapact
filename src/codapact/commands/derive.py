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

from codapact.commands.model import Arg, ArgKind, Command, CommandTree, Group
from codapact.core.diagnostics import Diagnostics
from codapact.core.naming import Name
from codapact.model.api import Api, HttpBinding, ParamLocation
from codapact.model.rewrite import admits_null, unwrap
from codapact.model.types import Alias, Enum, ListOf, Nullable, Primitive, Ref, ScalarKind, TypeExpr
from codapact.surface.model import Method, Namespace, Surface

GLOBAL_FLAGS = frozenset(
    {
        "output",
        "query",
        "pick",
        "dry-run",
        "verbose",
        "error-format",
        "base-url",
        "timeout",
        "profile",
        "config",
        "allow-private",
        "response-validation",
        "read-only",
        "slim",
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
    for param in method.params:
        flag = param.name
        kind, scalar, choices = classify(api, param.type)
        negated = kind is ArgKind.FLAG  # --flag also brings --no-flag
        position = (
            positions.get(param.source.param)
            if param.required
            and param.default is None
            and param.source.field is None
            and kind in (ArgKind.SCALAR, ArgKind.ENUM)
            else None
        )
        # --flag also brings --clear-flag where the request can carry an explicit null
        cleared = position is None and _clearable(api, method, param.source.param, param.type)
        while (
            flag.kebab in blocked
            or flag.kebab in used
            or (negated and f"no-{flag.kebab}" in used | blocked)
            or (cleared and f"clear-{flag.kebab}" in used | blocked)
        ):
            flag = Name(("arg",) + flag.words)
        used.add(flag.kebab)
        if negated:
            used.add(f"no-{flag.kebab}")
        if cleared:
            used.add(f"clear-{flag.kebab}")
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
                clear=Name(("clear",) + flag.words) if cleared else None,
            )
        )
    return Command(
        method.name,
        path + (method.name,),
        tuple(args),
        summary=method.summary or method.docs.split("\n", 1)[0],
        docs=method.docs,
        read_only=method.read_only,
        paginated=method.paging is not None,
        deprecated=method.deprecated,
        destructive=destructive,
        operation=method.operation,
        requires_one_of=_one_of(api, method, args),
        shadows=tuple(sorted(shadows)),
    )


def _clearable(api: Api, method: Method, param: str, expr: TypeExpr) -> bool:
    """Whether ``--clear-NAME`` can send JSON null for this argument.

    The type must admit null (other than the ``any`` scalar, whose JSON option already
    takes ``null``), and the value must travel where null survives: a JSON request
    body, or any non-HTTP binding (GraphQL variables). Query, header, cookie, and path
    values and form bodies drop or cannot spell null.
    """
    resolved = unwrap(api, expr)
    if isinstance(resolved, Primitive) and resolved.scalar is ScalarKind.ANY:
        return False
    if not admits_null(api, expr):
        return False
    binding = api.operation(method.operation).binding(HttpBinding)
    if binding is None:
        return True
    placement = next((p for p in binding.params if p.param == param), None)
    if placement is None or placement.location is not ParamLocation.BODY:
        return False
    media = (binding.request_media_type or "application/json").split(";")[0].strip().lower()
    return media == "application/json" or media.endswith("+json")


def _one_of(api: Api, method: Method, args: list[Arg]) -> tuple[tuple[str, ...], ...]:
    """Return option groups standing for a required parameter none of whose fields is required."""
    groups = []
    for param in api.operation(method.operation).params:
        members = [a for a in args if len(a.source) > 1 and a.source[0] == param.name]
        if param.required and members and not any(a.required for a in members):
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
    return method.operation.split("_", 1)[0] in DESTRUCTIVE_VERBS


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
