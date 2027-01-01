"""Built-in shaping transforms: select, rename, group, paginate, defaults, auth, prune."""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Callable, Mapping
from fnmatch import fnmatchcase
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from codapact.core.diagnostics import Diagnostics
from codapact.core.errors import ConfigError
from codapact.core.naming import Name
from codapact.model.api import (
    Api,
    AuthRequirement,
    CursorPagination,
    GraphQLBinding,
    HttpBinding,
    HttpParam,
    OffsetPagination,
    Operation,
    OperationKind,
    PagePagination,
    Pagination,
    Param,
    ParamLocation,
    Server,
)
from codapact.model.authspec import scheme_from_config
from codapact.model.merge import forget_merged_names
from codapact.model.rewrite import reachable_types, rename_types, unwrap
from codapact.model.types import (
    ListOf,
    Primitive,
    Record,
    Ref,
    ScalarKind,
    TypeExpr,
)
from codapact.shaping.base import TransformResult


def _name_matches(name: str, pattern: str) -> bool:
    """Match an operation name in any spelling: ``getIssue``, ``get-issue``, ``get_issue``."""
    return fnmatchcase(name, pattern) or fnmatchcase(_canonical(name), _canonical(pattern))


def _canonical(text: str) -> str:
    return text.replace("_", "").replace("-", "").lower()


def _path_matches(operation: Operation, pattern: str) -> bool:
    """Match ``/pets/*`` or ``GET /pets/*`` against the operation's HTTP binding."""
    binding = operation.binding(HttpBinding)
    if binding is None:
        return False
    method, _, path = pattern.strip().rpartition(" ")
    if method and method.upper() != binding.method.upper():
        return False
    return fnmatchcase(binding.path, path)


def _matches(operation: Operation, selector: Any) -> bool:
    if isinstance(selector, str):
        if selector.startswith("/") or " /" in selector:
            return _path_matches(operation, selector)
        return _name_matches(operation.name, selector)
    if not isinstance(selector, dict) or not selector:
        raise ConfigError("selectors must be a glob string or a non-empty mapping")
    unknown = set(selector) - {"name", "tag", "kind", "namespace", "read_only", "path"}
    if unknown:
        raise ConfigError(f"unknown selector keys {sorted(unknown)}")
    checks = []
    if "name" in selector:
        checks.append(_name_matches(operation.name, str(selector["name"])))
    if "path" in selector:
        checks.append(_path_matches(operation, str(selector["path"])))
    if "tag" in selector:
        checks.append(any(fnmatchcase(tag, str(selector["tag"])) for tag in operation.tags))
    if "kind" in selector:
        checks.append(operation.kind is OperationKind(selector["kind"]))
    if "namespace" in selector:
        checks.append(fnmatchcase(".".join(operation.namespace), str(selector["namespace"])))
    if "read_only" in selector:
        checks.append(operation.read_only is bool(selector["read_only"]))
    return all(checks)


def selection(config: Mapping[str, Any]) -> Callable[[Operation], bool]:
    """Return the predicate a ``select`` step applies, for filtering before translation."""
    include = _selectors(config, "include")
    exclude = _selectors(config, "exclude")

    def keep(operation: Operation) -> bool:
        return (not include or any(_matches(operation, s) for s in include)) and not any(
            _matches(operation, s) for s in exclude
        )

    return keep


def _selectors(config: Mapping[str, Any], key: str) -> list[Any]:
    value = config.get(key, [])
    if not isinstance(value, list):
        raise ConfigError(f"{key!r} must be a list")
    return value


class Prune:
    """Remove definitions no operation can reach."""

    name = "prune"

    def apply(
        self, api: Api, config: Mapping[str, Any], diagnostics: Diagnostics
    ) -> TransformResult:
        """Drop unreachable types."""
        keep = reachable_types(api)
        removed = sorted(d.name for d in api.types if d.name not in keep)
        api = dataclasses.replace(api, types=tuple(d for d in api.types if d.name in keep))
        return TransformResult(api, [{"transform": self.name, "removed_types": removed}])


class Select:
    """Keep operations matching ``include`` (default: all) and not matching ``exclude``."""

    name = "select"

    def apply(
        self, api: Api, config: Mapping[str, Any], diagnostics: Diagnostics
    ) -> TransformResult:
        """Filter operations, then prune unreachable types."""
        include = _selectors(config, "include")
        keep = selection(config)
        kept, removed = [], []
        for operation in api.operations:
            (kept if keep(operation) else removed).append(operation)
        for selector in include:
            if not any(_matches(op, selector) for op in api.operations):
                diagnostics.warning(
                    "shape.select.unmatched", f"include {selector!r} matched nothing"
                )
        if not kept:
            diagnostics.error("shape.select.empty", "selection removed every operation")
        api = dataclasses.replace(api, operations=tuple(kept))
        pruned = Prune().apply(api, {}, diagnostics)
        report = {
            "transform": self.name,
            "kept": [op.name for op in kept],
            "removed": [op.name for op in removed],
            "removed_types": pruned.report[0]["removed_types"],
        }
        return TransformResult(pruned.api, [report])


class Rename:
    """Rename operations, types, record fields (``Type.field``), and params (``op.param``)."""

    name = "rename"

    def apply(
        self, api: Api, config: Mapping[str, Any], diagnostics: Diagnostics
    ) -> TransformResult:
        """Apply every mapping; unknown targets are errors."""
        unknown = set(config) - {"operations", "types", "fields", "params", "patterns"}
        if unknown:
            raise ConfigError(f"unknown rename keys {sorted(unknown)}")
        changes: list[dict[str, str]] = []
        types = dict(config.get("types", {}))
        missing = set(types) - {d.name for d in api.types}
        for name in sorted(missing):
            diagnostics.error("shape.rename.unknown", f"unknown type {name!r}")
        api = rename_types(api, types)
        changes += [{"type": old, "to": new} for old, new in types.items()]

        operations = dict(config.get("operations", {}))
        names = {op.name for op in api.operations}
        for name, new in _pattern_renames(config.get("patterns", []), names, diagnostics).items():
            operations.setdefault(name, new)
        for old in sorted(set(operations) - names):
            diagnostics.error("shape.rename.unknown", f"unknown operation {old!r}")
        api = dataclasses.replace(
            api,
            operations=tuple(
                dataclasses.replace(op, name=operations.get(op.name, op.name))
                for op in api.operations
            ),
        )
        # A renamed operation takes the name it is given, not a merged source's name.
        api = forget_merged_names(api, [*operations, *map(str, operations.values())])
        changes += [{"operation": old, "to": new} for old, new in operations.items()]

        for key, new in dict(config.get("fields", {})).items():
            type_name, _, field_name = str(key).partition(".")
            api = self._field(api, type_name, field_name, str(new), diagnostics)
            changes.append({"field": key, "to": new})
        for key, new in dict(config.get("params", {})).items():
            op_name, _, param = str(key).partition(".")
            api = self._param(api, op_name, param, str(new), diagnostics)
            changes.append({"param": key, "to": new})
        return TransformResult(api, [{"transform": self.name, "changes": changes}])

    @staticmethod
    def _field(
        api: Api, type_name: str, field_name: str, new: str, diagnostics: Diagnostics
    ) -> Api:
        types = []
        found = False
        for definition in api.types:
            if isinstance(definition, Record) and definition.name == type_name:
                fields = []
                for f in definition.fields:
                    if f.name == field_name:
                        found = True
                        f = dataclasses.replace(f, name=new, wire_name=f.wire)
                    fields.append(f)
                groups = tuple(
                    tuple(new if name == field_name else name for name in group)
                    for group in definition.requires_one_of
                )
                definition = dataclasses.replace(
                    definition, fields=tuple(fields), requires_one_of=groups
                )
            types.append(definition)
        if not found:
            diagnostics.error("shape.rename.unknown", f"unknown field {type_name}.{field_name}")
        return dataclasses.replace(api, types=tuple(types))

    @staticmethod
    def _param(api: Api, op_name: str, param: str, new: str, diagnostics: Diagnostics) -> Api:
        operations = []
        found = False
        for op in api.operations:
            if op.name == op_name and any(p.name == param for p in op.params):
                found = True
                op = _rename_param(op, param, new)
            operations.append(op)
        if not found:
            diagnostics.error("shape.rename.unknown", f"unknown param {op_name}.{param}")
        return dataclasses.replace(api, operations=tuple(operations))


def _rename_param(op: Operation, old: str, new: str) -> Operation:
    params = tuple(dataclasses.replace(p, name=new) if p.name == old else p for p in op.params)
    bindings = []
    for binding in op.bindings:
        if isinstance(binding, HttpBinding):
            binding = dataclasses.replace(
                binding,
                params=tuple(
                    dataclasses.replace(p, param=new) if p.param == old else p
                    for p in binding.params
                ),
            )
        elif isinstance(binding, GraphQLBinding):
            binding = dataclasses.replace(
                binding,
                variables=tuple((new if p == old else p, v) for p, v in binding.variables),
            )
        bindings.append(binding)
    pagination = op.pagination
    if isinstance(pagination, CursorPagination) and pagination.cursor_param == old:
        pagination = dataclasses.replace(pagination, cursor_param=new)
    if isinstance(pagination, OffsetPagination):
        if pagination.offset_param == old:
            pagination = dataclasses.replace(pagination, offset_param=new)
        if pagination.limit_param == old:
            pagination = dataclasses.replace(pagination, limit_param=new)
    if isinstance(pagination, PagePagination) and pagination.page_param == old:
        pagination = dataclasses.replace(pagination, page_param=new)
    return dataclasses.replace(op, params=params, bindings=tuple(bindings), pagination=pagination)


class Group:
    """Assign namespaces: ``by: tag``, ``by: path`` (HTTP), or explicit ``operations`` globs."""

    name = "group"

    def apply(
        self, api: Api, config: Mapping[str, Any], diagnostics: Diagnostics
    ) -> TransformResult:
        """Set ``Operation.namespace`` for matching operations."""
        by = config.get("by")
        explicit = dict(config.get("operations", {}))
        if by not in (None, "tag", "path"):
            raise ConfigError("group 'by' must be 'tag' or 'path'")
        assigned: dict[str, str] = {}
        operations = []
        for op in api.operations:
            namespace = op.namespace
            if by == "tag" and op.tags:
                namespace = (Name.parse(op.tags[0]).snake,)
            elif by == "path":
                binding = op.binding(HttpBinding)
                segment = _first_literal_segment(binding.path) if binding else None
                if segment:
                    namespace = (Name.parse(segment).snake,)
            for pattern, target in explicit.items():
                if fnmatchcase(op.name, pattern):
                    namespace = tuple(
                        Name.parse(part).snake for part in str(target).split(".") if part
                    )
            if namespace != op.namespace:
                assigned[op.name] = ".".join(namespace)
            operations.append(dataclasses.replace(op, namespace=namespace))
        api = dataclasses.replace(api, operations=tuple(operations))
        return TransformResult(api, [{"transform": self.name, "assigned": assigned}])


def _first_literal_segment(path: str) -> str | None:
    for segment in path.strip("/").split("/"):
        if segment and not segment.startswith("{") and not re.fullmatch(r"v\d+", segment):
            return segment
    return None


class Paginate:
    """Declare cursor, offset, or page pagination for operations matching ``operations``.

    An operation named exactly is checked strictly. One matched only by a pattern
    (a glob or a selector mapping) that lacks the param or items path is skipped
    with a warning, so ``"*_list"`` can cover a family of operations.
    """

    name = "paginate"

    def apply(
        self, api: Api, config: Mapping[str, Any], diagnostics: Diagnostics
    ) -> TransformResult:
        """Attach a validated ``Pagination`` to each matching operation."""
        patterns = _selectors(config, "operations")
        style = config.get("style", "cursor")
        if style not in {"cursor", "offset", "page"}:
            raise ConfigError("paginate 'style' must be 'cursor', 'offset', or 'page'")
        items = _path(config.get("items"), "items", allow_root=True)
        applied: list[str] = []
        skipped: list[str] = []
        operations = []
        for op in api.operations:
            if not any(_matches(op, p) for p in patterns):
                operations.append(op)
                continue
            where = f"operations.{op.name}"
            explicit = op.name in patterns
            checks = Diagnostics()
            pagination = _pagination(api, op, config, style, items, checks, where)
            if checks.has_errors and not explicit:
                reasons = "; ".join(d.message for d in checks)
                diagnostics.warning("shape.paginate.skipped", f"not paginated: {reasons}", where)
                skipped.append(op.name)
                operations.append(op)
                continue
            diagnostics.extend(checks)
            operations.append(dataclasses.replace(op, pagination=pagination))
            applied.append(op.name)
        if not applied and not skipped:
            diagnostics.warning("shape.paginate.unmatched", f"{patterns!r} matched nothing")
        api = dataclasses.replace(api, operations=tuple(operations))
        report = {"transform": self.name, "operations": applied, "skipped": skipped}
        return TransformResult(api, [report])


def _pagination(
    api: Api,
    op: Operation,
    config: Mapping[str, Any],
    style: str,
    items: tuple[str, ...],
    diagnostics: Diagnostics,
    where: str,
) -> Pagination:
    pagination: Pagination
    if style == "cursor":
        pagination = CursorPagination(
            str(config.get("param", "cursor")), _path(config.get("next"), "next"), items
        )
        param = pagination.cursor_param
        _resolve(api, op.result, pagination.next_cursor, diagnostics, where)
    elif style == "offset":
        limit = config.get("limit_param")
        pagination = OffsetPagination(
            str(config.get("param", "offset")), items, str(limit) if limit else None
        )
        param = pagination.offset_param
    else:
        start = config.get("start", 1)
        if not isinstance(start, int) or isinstance(start, bool):
            raise ConfigError("paginate 'start' must be an integer")
        pagination = PagePagination(str(config.get("param", "page")), items, start)
        param = pagination.page_param
    found = next((p for p in op.params if p.name == param), None)
    if found is None:
        diagnostics.error("shape.paginate", f"operation has no param {param!r}", where)
    elif style != "cursor" and not _is_integer(api, found.type):
        diagnostics.error("shape.paginate", f"{style} param {param!r} must be an integer", where)
    item = _resolve(api, op.result, items, diagnostics, where)
    if not items and op.result is None:
        diagnostics.error("shape.paginate", "operation has no result to page through", where)
    if item is not None and not isinstance(unwrap(api, item), ListOf):
        diagnostics.error("shape.paginate", "items path must resolve to a list", where)
    return pagination


def _is_integer(api: Api, expr: TypeExpr) -> bool:
    resolved = unwrap(api, expr)
    return isinstance(resolved, Primitive) and resolved.scalar is ScalarKind.INTEGER


def _path(value: Any, key: str, *, allow_root: bool = False) -> tuple[str, ...]:
    """Split a dotted path; with ``allow_root``, ``$`` means the result itself."""
    if allow_root and value == "$":
        return ()
    if not isinstance(value, str) or not value:
        hint = " ('$' for the result itself)" if allow_root else ""
        raise ConfigError(f"paginate {key!r} must be a dotted field path{hint}")
    return tuple(value.split("."))


def _resolve(
    api: Api, expr: TypeExpr | None, path: tuple[str, ...], diagnostics: Diagnostics, where: str
) -> TypeExpr | None:
    current = expr
    for part in path:
        current = unwrap(api, current) if current is not None else None
        definition = api.type(current.name) if isinstance(current, Ref) else None
        if not isinstance(definition, Record):
            diagnostics.error("shape.paginate", f"cannot resolve {'.'.join(path)!r}", where)
            return None
        match = next((f for f in definition.fields if f.name == part), None)
        if match is None:
            diagnostics.error("shape.paginate", f"no field {part!r} in {definition.name}", where)
            return None
        current = match.type
    return current


class Defaults:
    """Give params a default value, making them optional (``op_glob.param: value``).

    The runtime sends the default whenever the caller omits the argument, so a
    required path param such as ``plan_id`` can default to ``last-used``.
    """

    name = "defaults"

    def apply(
        self, api: Api, config: Mapping[str, Any], diagnostics: Diagnostics
    ) -> TransformResult:
        """Set ``default`` and clear ``required`` on every matching param."""
        unknown = set(config) - {"params"}
        if unknown:
            raise ConfigError(f"unknown defaults keys {sorted(unknown)}")
        params = config.get("params", {})
        if not isinstance(params, Mapping) or not params:
            raise ConfigError("defaults.params must be a non-empty mapping of op.param: value")
        hits: dict[str, list[str]] = {str(key): [] for key in params}
        operations = []
        for op in api.operations:
            new_params = []
            for param in op.params:
                for key, value in params.items():
                    glob, _, name = str(key).rpartition(".")
                    if not glob or not name:
                        raise ConfigError(f"defaults key {key!r} must look like 'op_glob.param'")
                    if param.name == name and fnmatchcase(op.name, glob):
                        if value is None or isinstance(value, dict | list):
                            raise ConfigError(f"default for {key!r} must be a scalar")
                        param = dataclasses.replace(param, required=False, default=value)
                        hits[str(key)].append(op.name)
                        break
                new_params.append(param)
            operations.append(dataclasses.replace(op, params=tuple(new_params)))
        for key, matched in hits.items():
            if not matched:
                diagnostics.warning("shape.defaults.unmatched", f"{key!r} matched no param")
        api = dataclasses.replace(api, operations=tuple(operations))
        return TransformResult(api, [{"transform": self.name, "params": hits}])


class Headers:
    """Send fixed headers with operations (``op_glob: {Header-Name: value}``).

    ```yaml
    - headers:
        add_attachment: {X-Atlassian-Token: no-check}
        "POST /rest/*": {X-Requested-With: codapact}
    ```

    Keys are selectors as in ``select`` (name globs in any spelling, or path globs). Each
    header becomes an optional header param whose default is the value, so it is sent
    unless the caller overrides it; a header the contract already declares gets the
    default instead.
    """

    name = "headers"

    def apply(
        self, api: Api, config: Mapping[str, Any], diagnostics: Diagnostics
    ) -> TransformResult:
        """Add (or default) header params on every matching HTTP operation."""
        if not isinstance(config, Mapping) or not config:
            raise ConfigError("headers must map operation selectors to {Header: value}")
        for selector, headers in config.items():
            if not isinstance(headers, Mapping) or not headers:
                raise ConfigError(f"headers.{selector} must map header names to values")
            for header, value in headers.items():
                if not re.fullmatch(r"[A-Za-z0-9!#$%&'*+.^_`|~-]+", str(header)):
                    raise ConfigError(f"headers.{selector}: invalid header name {header!r}")
                if not isinstance(value, str | int | float) or isinstance(value, bool):
                    raise ConfigError(f"headers.{selector}.{header} must be a string or number")
        hits: dict[str, list[str]] = {str(key): [] for key in config}
        operations = []
        for op in api.operations:
            for selector, headers in config.items():
                if op.binding(HttpBinding) is not None and _matches(op, selector):
                    op = _with_headers(op, headers)
                    hits[str(selector)].append(op.name)
            operations.append(op)
        for key, matched in hits.items():
            if not matched:
                diagnostics.warning("shape.headers.unmatched", f"{key!r} matched no operation")
        api = dataclasses.replace(api, operations=tuple(operations))
        return TransformResult(api, [{"transform": self.name, "operations": hits}])


def _with_headers(op: Operation, headers: Mapping[str, Any]) -> Operation:
    binding = op.binding(HttpBinding)
    assert binding is not None  # noqa: S101 - checked by the caller
    params = list(op.params)
    placements = list(binding.params)
    for header, raw in headers.items():
        wire, value = str(header), str(raw)
        existing = next(
            (
                p
                for p in placements
                if p.location is ParamLocation.HEADER and p.wire_name.lower() == wire.lower()
            ),
            None,
        )
        if existing is not None:
            params = [
                dataclasses.replace(p, required=False, default=value)
                if p.name == existing.param
                else p
                for p in params
            ]
            continue
        taken = {p.name for p in params}
        name = base = Name.parse(wire).snake
        counter = 2
        while name in taken:
            name, counter = f"{base}_{counter}", counter + 1
        params.append(
            Param(
                name,
                Primitive(ScalarKind.STRING),
                required=False,
                docs=f"{wire} header",
                default=value,
            )
        )
        placements.append(HttpParam(name, ParamLocation.HEADER, wire))
    new_binding = dataclasses.replace(binding, params=tuple(placements))
    bindings = tuple(new_binding if b is binding else b for b in op.bindings)
    return dataclasses.replace(op, params=tuple(params), bindings=bindings)


class Auth:
    """Add auth schemes and attach them to operations (for contracts that omit them).

    ```yaml
    - auth:
        schemes: {token: bearer}          # see codapact.model.authspec for every spelling
        operations: ["*"]                 # globs or selectors; default every operation
        optional: true                    # also allow anonymous calls (default false)
        alternative: true                 # add to the operation's existing schemes instead
    ```

    Every listed scheme is required together; with ``alternative`` they become one more
    way to authenticate next to what the operation already accepts (a browser session
    beside an API token). With ``optional`` the credential is
    sent when configured and the call goes out anonymously otherwise. A later step
    may name a scheme again (with the same definition) to change which operations
    require it.
    """

    name = "auth"

    def apply(
        self, api: Api, config: Mapping[str, Any], diagnostics: Diagnostics
    ) -> TransformResult:
        """Register the schemes and set each matching operation's requirement."""
        unknown = set(config) - {"schemes", "operations", "optional", "alternative"}
        if unknown:
            raise ConfigError(f"unknown auth keys {sorted(unknown)}")
        raw = config.get("schemes")
        if not isinstance(raw, Mapping) or not raw:
            raise ConfigError("auth.schemes must map scheme names to kinds")
        schemes = tuple(scheme_from_config(str(name), spec) for name, spec in raw.items())
        existing = {s.name: s for s in api.auth_schemes}
        clash = sorted(s.name for s in schemes if s.name in existing and existing[s.name] != s)
        if clash:
            raise ConfigError(f"auth schemes already defined differently: {clash}")
        added = tuple(s for s in schemes if s.name not in existing)
        patterns = _selectors(config, "operations") if "operations" in config else ["*"]
        required = tuple(sorted(s.name for s in schemes))
        alternatives: tuple[tuple[str, ...], ...] = (required,)
        if config.get("optional", False):
            alternatives += ((),)
        applied: list[str] = []
        operations = []
        for op in api.operations:
            if any(_matches(op, p) for p in patterns):
                if config.get("alternative", False):
                    # anonymous access, if allowed, stays last: the first satisfiable wins
                    old = op.auth.alternatives
                    merged = tuple(a for a in old if a)
                    merged += tuple(a for a in alternatives if a and a not in merged)
                    if () in old or () in alternatives:
                        merged += ((),)
                    op = dataclasses.replace(op, auth=AuthRequirement(merged))
                else:
                    op = dataclasses.replace(op, auth=AuthRequirement(alternatives))
                applied.append(op.name)
            operations.append(op)
        if not applied:
            diagnostics.warning("shape.auth.unmatched", f"{patterns!r} matched nothing")
        schemes_now = api.auth_schemes + added
        if not config.get("alternative", False):
            # schemes this replaced and nothing else uses would only clutter auth status
            used = {name for op in operations for alt in op.auth.alternatives for name in alt}
            dropped = [s.name for s in schemes_now if s.name not in used]
            schemes_now = tuple(s for s in schemes_now if s.name in used)
            if dropped:
                diagnostics.info("shape.auth.dropped", f"unused auth schemes removed: {dropped}")
        api = dataclasses.replace(api, auth_schemes=schemes_now, operations=tuple(operations))
        return TransformResult(
            api, [{"transform": self.name, "schemes": list(required), "operations": applied}]
        )


def _has_path_suffix(url: str, prefix: str) -> bool:
    return urlsplit(url).path.rstrip("/").endswith(prefix)  # prefix starts with /


def _strip_path(url: str, prefix: str) -> str:
    """Remove ``prefix`` from the end of the URL's path (never from its host)."""
    parts = urlsplit(url)
    path = parts.path.rstrip("/").removesuffix(prefix)
    return urlunsplit(parts._replace(path=path)).rstrip("/")


class ServerTransform:
    """Change the default server and move a shared path prefix into every operation path.

    ```yaml
    - server: {url: "https://your-site.atlassian.net", prefix: /wiki/api/v2}
    ```

    With ``prefix``, the server URL loses that prefix (if it ends with it) and each HTTP
    path gains it, so ``--base-url`` is the site and not the API root. ``url`` replaces
    the default server (for contracts whose server is a template such as
    ``https://{your-domain}``).
    """

    name = "server"

    def apply(
        self, api: Api, config: Mapping[str, Any], diagnostics: Diagnostics
    ) -> TransformResult:
        """Rewrite the default server and the HTTP paths."""
        if not isinstance(config, Mapping) or set(config) - {"url", "prefix", "docs"} or not config:
            raise ConfigError("server takes url, prefix and docs")
        prefix = str(config.get("prefix") or "").rstrip("/")
        if prefix and not prefix.startswith("/"):
            raise ConfigError("server.prefix must start with /")
        servers = list(api.servers)
        if "url" in config:
            url = str(config["url"]).rstrip("/")
            docs = str(config.get("docs") or (servers[0].docs if servers else ""))
            servers = [Server(url, docs), *servers[1:]]
        elif prefix:
            if not servers or not all(_has_path_suffix(s.url, prefix) for s in servers):
                raise ConfigError(f"server.prefix {prefix} is not the end of every server URL path")
            servers = [dataclasses.replace(s, url=_strip_path(s.url, prefix)) for s in servers]
        operations = []
        for op in api.operations:
            binding = op.binding(HttpBinding)
            if prefix and binding is not None:  # the prefix left the server: every path gains it
                moved = dataclasses.replace(binding, path=prefix + binding.path)
                op = dataclasses.replace(
                    op, bindings=tuple(moved if b is binding else b for b in op.bindings)
                )
            operations.append(op)
        del diagnostics
        api = dataclasses.replace(api, servers=tuple(servers), operations=tuple(operations))
        return TransformResult(
            api,
            [
                {
                    "transform": self.name,
                    "server": servers[0].url if servers else "",
                    "prefix": prefix,
                }
            ],
        )


BUILTIN_TRANSFORMS = (
    Select(),
    ServerTransform(),
    Rename(),
    Group(),
    Paginate(),
    Defaults(),
    Headers(),
    Auth(),
    Prune(),
)


def _pattern_renames(patterns: Any, names: set[str], diagnostics: Diagnostics) -> dict[str, str]:
    """Expand ``[{match: regex, replace: template}]`` into an operation rename map.

    The first pattern that fully matches a name wins; explicit ``operations`` entries
    take precedence over patterns.
    """
    if not isinstance(patterns, list):
        raise ConfigError("rename.patterns must be a list of {match, replace}")
    compiled: list[tuple[re.Pattern[str], str]] = []
    for entry in patterns:
        if not isinstance(entry, Mapping) or set(entry) != {"match", "replace"}:
            raise ConfigError("each rename pattern needs exactly 'match' and 'replace'")
        try:
            compiled.append((re.compile(str(entry["match"])), str(entry["replace"])))
        except re.error as error:
            raise ConfigError(f"invalid rename pattern {entry['match']!r}: {error}") from None
    result: dict[str, str] = {}
    for pattern, template in compiled:
        hits = 0
        for name in sorted(names):
            match = pattern.fullmatch(name)
            if match is None or name in result:
                continue
            result[name] = match.expand(template)
            hits += 1
        if not hits:
            diagnostics.warning(
                "shape.rename.unused", f"rename pattern {pattern.pattern!r} matched nothing"
            )
    return result
