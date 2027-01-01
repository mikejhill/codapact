"""OpenAPI 3.0/3.1 to semantic model.

Named component schemas stay named (``Ref``), so shared and recursive models
survive translation. Inline objects, enums, and unions are hoisted into named
definitions derived from their position (``GetPetResponse``, ``PetStatus``).
"""

from __future__ import annotations

import contextlib
import dataclasses
import itertools
import json
import math
import re
import urllib.parse
from collections.abc import Callable, Mapping
from http import HTTPStatus
from typing import Any

from codapact.core.diagnostics import Diagnostic, Diagnostics, Severity
from codapact.core.errors import ContractError
from codapact.core.naming import Name
from codapact.model import api as m
from codapact.model import types as t
from codapact.model.rewrite import reachable_types
from codapact.sources.base import SourceInput, SourceResult, option_bool
from codapact.sources.loader import parse_structured

METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")
PROTOCOL_KEY = "x-codapact-protocol"
SAFE_METHODS = {"get", "head", "options", "trace"}
IDEMPOTENT_METHODS = SAFE_METHODS | {"put", "delete"}
SCHEMA_KEYS_IGNORED = {
    "description",
    "title",
    "example",
    "examples",
    "default",
    "deprecated",
    "readOnly",
    "writeOnly",
    "xml",
    "externalDocs",
    "$comment",
    "$schema",
    "$id",
    "contentMediaType",
    "contentEncoding",
}
SCHEMA_KEYS_SUPPORTED = {
    "type",
    "format",
    "properties",
    "required",
    "items",
    "additionalProperties",
    "enum",
    "const",
    "nullable",
    "allOf",
    "oneOf",
    "anyOf",
    "discriminator",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "minLength",
    "maxLength",
    "pattern",
    "minItems",
    "maxItems",
    "uniqueItems",
    "minProperties",
    "maxProperties",
    "multipleOf",
    "$ref",
}
MAX_DEFINITIONS = 20_000
FORM_MEDIA = ("multipart/form-data", "application/x-www-form-urlencoded")
JSON_MEDIA = re.compile(r"application/(?:[\w.+-]+\+)?json(?:;.*)?\Z", re.IGNORECASE)
FILE_MEDIA = re.compile(r"[\w.+-]+/(?:\*|[\w.+-]+)\s*(?:;.*)?\Z")
"""Any media type or range (``image/*``) that names its main type."""


class Unsupported(Exception):
    """Internal signal: the current element uses an unsupported feature."""


class OpenApiSource:
    """Source plugin for OpenAPI 3.0.x and 3.1.x documents."""

    name = "openapi"

    def parse(self, source: SourceInput) -> SourceResult:
        """Translate the document; see ``Source.parse``."""
        diagnostics = Diagnostics()
        try:
            strict = option_bool(source.options, "strict", True)
            document = parse_structured(source.document)
            api = _Translator(
                document, strict=strict, diagnostics=diagnostics, keep=source.keep
            ).translate()
        except (ContractError, TypeError) as error:
            diagnostics.error("openapi.invalid", str(error))
            return SourceResult(None, diagnostics)
        return SourceResult(api, diagnostics)


class _Translator:
    def __init__(
        self,
        doc: dict[str, Any],
        *,
        strict: bool,
        diagnostics: Diagnostics,
        keep: Callable[[m.Operation], bool] | None = None,
    ) -> None:
        self.doc = doc
        self.keep = keep
        self.strict = strict
        self.diagnostics = diagnostics
        self.definitions: dict[str, t.TypeDef] = {}
        self.component_names: dict[str, str] = {}
        self.nullable_components: set[str] = set()
        self.pending: set[str] = set()
        self.v31 = False
        self.component_errors: dict[str, list[Diagnostic]] = {}
        self.defining: list[str] = []  # components being translated, innermost last
        self.depends: dict[str, set[str]] = {}  # component -> components it translated
        self.secret_checks: list[tuple[t.TypeExpr | None, str, list[str], str | None]] = []
        self.scalar_bases: dict[str, tuple[dict[str, Any] | None, dict[str, Any] | None]] = {}

    # ----------------------------------------------------------------- utilities
    def unsupported(self, message: str, where: str) -> None:
        if self.strict:
            self.diagnostics.error("openapi.unsupported", message, where)
        else:
            self.diagnostics.warning("openapi.degraded", message, where)
        raise Unsupported(message)

    def pointer(self, ref: str, where: str) -> Any:
        fragment = _fragment(ref)
        if fragment is None:
            self.unsupported("external references are not supported", where)
            raise AssertionError  # pragma: no cover - unsupported always raises
        if fragment and not fragment.startswith("/"):
            self.unsupported(f"named anchor references ({ref!r}) are not supported", where)
        node: Any = self.doc
        for token in fragment[1:].split("/") if fragment else []:
            token = token.replace("~1", "/").replace("~0", "~")
            if isinstance(node, dict) and token in node:
                node = node[token]
            elif isinstance(node, list) and token.isdigit() and int(token) < len(node):
                node = node[int(token)]
            else:
                raise ContractError(f"{where}: unresolved reference {ref!r}")
        return node

    def deref(self, node: Any, where: str) -> Any:
        """Follow non-schema references (parameters, responses, request bodies)."""
        seen: set[str] = set()
        while isinstance(node, dict) and "$ref" in node:
            ref = node["$ref"]
            if not isinstance(ref, str) or ref in seen:
                raise ContractError(f"{where}: circular or invalid reference")
            seen.add(ref)
            node = self.pointer(ref, where)
        return node

    def distinct(self, name: str, taken: set[str], where: str) -> str:
        """Claim ``name`` in ``taken``, suffixing it when two wire names normalize alike."""
        unique, counter = name, 2
        while unique in taken:
            unique, counter = f"{name}_{counter}", counter + 1
        if unique != name:
            self.diagnostics.warning(
                "openapi.name-collision",
                f"{name!r} is already used here; renamed to {unique!r}",
                where,
            )
        taken.add(unique)
        return unique

    def unique_name(self, base: str) -> str:
        name = base
        counter = 2
        while name in self.definitions or name in self.pending:
            name = f"{base}{counter}"
            counter += 1
        return name

    def add(self, definition: t.TypeDef) -> t.Ref:
        if len(self.definitions) >= MAX_DEFINITIONS:
            raise ContractError("too many type definitions")
        self.definitions[definition.name] = definition
        self.pending.discard(definition.name)
        return t.Ref(definition.name)

    # ----------------------------------------------------------------- top level
    def translate(self) -> m.Api:
        version = str(self.doc.get("openapi", ""))
        if not re.fullmatch(r"3\.[01]\.\d+", version):
            raise ContractError("supported versions: OpenAPI 3.0.x and 3.1.x")
        self.v31 = version.startswith("3.1.")
        info = self.doc.get("info")
        if not isinstance(info, dict) or not isinstance(info.get("title"), str):
            raise ContractError("info.title is required")
        paths = self.doc.get("paths", {})
        if not isinstance(paths, dict):
            raise ContractError("paths must be an object")
        components = self.doc.get("components", {})
        schemas = components.get("schemas", {}) if isinstance(components, dict) else {}
        for raw, schema in schemas.items():
            self.component_names[raw] = _type_name(raw)
            if _admits_null(schema):
                self.nullable_components.add(raw)
        component_errors = self.component_errors
        for raw in schemas:
            if self.component_names[raw] not in self.definitions:
                self.define_component(raw)
        schemes = self.security_schemes(components)
        operations: list[m.Operation] = []
        used: set[str] = set()
        found: list[tuple[m.Operation, str, str, str, bool]] = []
        skipped = 0
        for path, item in paths.items():
            if not isinstance(item, dict):
                raise ContractError(f"paths.{path} must be an object")
            item = self.deref(item, f"paths.{path}")
            for method in METHODS:
                if method not in item:
                    continue
                where = f"paths.{path}.{method}"
                if self.keep is not None and not self.keep(
                    self.preview(path, method, item[method])
                ):
                    skipped += 1
                    continue
                try:
                    operation = self.operation(path, method, item, item[method], where)
                except Unsupported:
                    continue
                raw_id = item[method].get("operationId")
                explicit = isinstance(raw_id, str) and bool(raw_id)
                found.append((operation, method, path, where, explicit))
        # Names the contract gives are reserved first, so repairing a duplicate (or a
        # name derived from a path) never takes a name another operation owns.
        reserved = {operation.name for operation, *_, explicit in found if explicit}
        for operation, method, path, where, explicit in found:
            taken = operation.name in used or (not explicit and operation.name in reserved)
            if taken and not self.strict:
                # A contract bug (one operationId on two paths): name the later one
                # after its method and path, as if it had no operationId.
                derived = base = _derive_operation_name(method, path)
                number = 2
                while derived in used or derived in reserved:
                    derived, number = f"{base}_{number}", number + 1
                self.diagnostics.warning(
                    "openapi.duplicate-name",
                    f"operation name {operation.name!r} is taken; named {derived!r}",
                    where,
                )
                operation = dataclasses.replace(operation, name=derived)
            if operation.name in used:
                raise ContractError(f"{where}: duplicate operation name {operation.name!r}")
            used.add(operation.name)
            operations.append(operation)
        if not operations:
            self.diagnostics.warning("openapi.empty", "contract declares no supported operations")
        self.check_secrets()
        api = m.Api(
            name=info["title"],
            version=str(info.get("version", "")),
            operations=tuple(operations),
            types=tuple(self.definitions[k] for k in sorted(self.definitions)),
            auth_schemes=schemes,
            servers=self.servers(),
            docs=str(info.get("description", "")),
            source=f"openapi-{version}",
        )
        if self.keep is not None:
            self.report_selected(api, component_errors, skipped)
        return api

    def report_selected(
        self, api: m.Api, component_errors: dict[str, list[Diagnostic]], skipped: int
    ) -> None:
        """Report schema problems only for schemas the selected operations reach."""
        reachable = set(reachable_types(api))
        pending = list(reachable)
        while pending:  # what a reachable component copied from (allOf members, ...)
            for name in self.depends.get(pending.pop(), ()):
                if name not in reachable:
                    reachable.add(name)
                    pending.append(name)
        ignored = 0
        for name, errors in component_errors.items():
            if name in reachable:
                self.diagnostics.extend(errors)
            else:
                ignored += len(errors)
        if skipped:
            self.diagnostics.info(
                "openapi.select", f"select skipped {skipped} operation(s) before translation"
            )
        if ignored:
            self.diagnostics.warning(
                "model.outside-selection",
                f"{ignored} problem(s) in schemas only unselected operations use were ignored",
            )

    def preview(self, path: str, method: str, op: Any) -> m.Operation:
        """The parts of an operation a selector can match, without translating it."""
        op = op if isinstance(op, dict) else {}
        read_only = method in SAFE_METHODS
        return m.Operation(
            name=self.operation_name(op, method, path),
            kind=m.OperationKind.QUERY if read_only else m.OperationKind.MUTATION,
            params=(),
            result=None,
            bindings=(m.HttpBinding(method.upper(), path, (), ()),),
            tags=tuple(str(tag) for tag in op.get("tags", []) or []),
            read_only=read_only,
            idempotent=method in IDEMPOTENT_METHODS,
        )

    @staticmethod
    def operation_name(op: dict[str, Any], method: str, path: str) -> str:
        raw_id = op.get("operationId")
        return (
            Name.parse(raw_id).snake
            if isinstance(raw_id, str) and raw_id
            else _derive_operation_name(method, path)
        )

    def servers(self) -> tuple[m.Server, ...]:
        result = []
        for server in self.doc.get("servers", []) or []:
            url = str(server.get("url", ""))
            for key, variable in (server.get("variables") or {}).items():
                url = url.replace("{" + key + "}", str(variable.get("default", "")))
            result.append(m.Server(url.rstrip("/"), str(server.get("description", ""))))
        return tuple(result)

    def security_schemes(self, components: Any) -> tuple[m.AuthScheme, ...]:
        raw = components.get("securitySchemes", {}) if isinstance(components, dict) else {}
        result = []
        for name, scheme in raw.items():
            scheme = self.deref(scheme, f"components.securitySchemes.{name}")
            kind = scheme.get("type")
            docs = str(scheme.get("description", ""))
            if kind == "http" and str(scheme.get("scheme", "")).lower() in {"bearer", "basic"}:
                auth_kind = (
                    m.AuthKind.BEARER if scheme["scheme"].lower() == "bearer" else m.AuthKind.BASIC
                )
                result.append(m.AuthScheme(name, auth_kind, docs=docs))
            elif kind == "apiKey" and scheme.get("in") in {"header", "query", "cookie"}:
                result.append(
                    m.AuthScheme(
                        name,
                        m.AuthKind.API_KEY,
                        location=m.ParamLocation(scheme["in"]),
                        wire_name=str(scheme["name"]),
                        docs=docs,
                    )
                )
            elif kind == "oauth2":
                result.append(
                    m.AuthScheme(
                        name,
                        m.AuthKind.OAUTH2,
                        flows=_oauth_flows(scheme.get("flows")),
                        docs=docs,
                    )
                )
            elif kind == "openIdConnect" and isinstance(scheme.get("openIdConnectUrl"), str):
                result.append(
                    m.AuthScheme(
                        name,
                        m.AuthKind.OAUTH2,
                        discovery_url=scheme["openIdConnectUrl"],
                        docs=docs,
                    )
                )
            else:
                # Kept as CUSTOM so operations still declare it; callers plug in an
                # Authenticator (digest, mutual TLS, request signing, vendor schemes).
                label = f"{kind}/{scheme.get('scheme')}" if kind == "http" else str(kind)
                result.append(
                    m.AuthScheme(name, m.AuthKind.CUSTOM, docs=docs or f"{label} (custom)")
                )
                self.diagnostics.info(
                    "openapi.auth-custom",
                    f"security scheme {label!r} needs a custom authenticator at runtime",
                    f"components.securitySchemes.{name}",
                )
        return tuple(result)

    # ----------------------------------------------------------------- operations
    def operation(
        self, path: str, method: str, item: dict[str, Any], op: Any, where: str
    ) -> m.Operation:
        if not isinstance(op, dict):
            raise ContractError(f"{where} must be an object")
        if op.get("callbacks"):
            self.diagnostics.info("openapi.ignored", "callbacks are ignored", where)
        name = self.operation_name(op, method, path)
        type_base = Name.parse(name).pascal
        params: list[m.Param] = []
        http_params: list[m.HttpParam] = []
        merged: dict[tuple[str, str], Any] = {}
        for raw in [*item.get("parameters", []), *op.get("parameters", [])]:
            parameter = self.deref(raw, where)
            merged[(parameter.get("in"), parameter.get("name"))] = parameter
        taken: set[str] = set()
        for (location, wire), parameter in merged.items():
            pwhere = f"{where}.parameters.{wire}"
            if location not in {"path", "query", "header", "cookie"} or not isinstance(wire, str):
                raise ContractError(f"{pwhere}: invalid parameter")
            if "content" in parameter:
                self.unsupported("parameters with content maps are not supported", pwhere)
            style = parameter.get("style")
            if style == "deepObject" and location != "query":
                self.unsupported("deepObject style is only valid in the query", pwhere)
            if style not in (None, "form", "simple", "deepObject"):
                self.unsupported(f"parameter style {style!r} is not supported", pwhere)
            param_name = _identifier(wire)
            if param_name in taken:
                param_name = f"{location}_{param_name}"
            param_name = self.distinct(param_name, taken, pwhere)
            schema = parameter.get("schema", {})
            expr = self.expr(schema, type_base + Name.parse(param_name).pascal, pwhere)
            required = bool(parameter.get("required", location == "path"))
            params.append(
                m.Param(
                    param_name,
                    expr,
                    required=required,
                    docs=str(parameter.get("description", "")),
                    deprecated=bool(parameter.get("deprecated", False)),
                    default=_default(schema),
                )
            )
            http_params.append(
                m.HttpParam(
                    param_name,
                    m.ParamLocation(location),
                    wire,
                    explode=bool(parameter.get("explode", location in {"query", "cookie"})),
                    style="deepObject" if style == "deepObject" else "form",
                )
            )
        request_media = None
        if "requestBody" in op:
            body = self.deref(op["requestBody"], where)
            media, schema = self.pick_request_content(
                body.get("content", {}), f"{where}.requestBody"
            )
            if media is None:
                self.unsupported(
                    "request body media types are not supported "
                    "(supported: JSON, multipart/form-data, application/x-www-form-urlencoded, "
                    "text/*, binary)",
                    f"{where}.requestBody",
                )
            request_media = media
            body_name = "body" if "body" not in taken else "request_body"
            body_name = self.distinct(body_name, taken, f"{where}.requestBody")
            params.append(
                m.Param(
                    body_name,
                    self.expr(schema, type_base + "Body", f"{where}.requestBody"),
                    required=bool(body.get("required", False)),
                    docs=str(body.get("description", "")),
                )
            )
            http_params.append(m.HttpParam(body_name, m.ParamLocation.BODY, body_name))
        result, errors, responses = self.responses(op.get("responses", {}), type_base, where)
        security = op.get("security", self.doc.get("security"))
        auth = m.AuthRequirement(
            tuple(tuple(sorted(requirement)) for requirement in security)
            if isinstance(security, list) and security
            else ((),)
        )
        read_only = method in SAFE_METHODS
        return m.Operation(
            name=name,
            kind=m.OperationKind.QUERY if read_only else m.OperationKind.MUTATION,
            params=tuple(params),
            result=result,
            errors=errors,
            bindings=(
                *self.custom_binding(item, op, where),
                m.HttpBinding(
                    method.upper(),
                    path,
                    tuple(http_params),
                    responses,
                    request_media_type=request_media,
                ),
            ),
            auth=auth,
            tags=tuple(str(tag) for tag in op.get("tags", [])),
            docs=str(op.get("description", "")),
            summary=str(op.get("summary", "")),
            deprecated=bool(op.get("deprecated", False)),
            read_only=read_only,
            idempotent=method in IDEMPOTENT_METHODS,
        )

    def custom_binding(
        self, item: dict[str, Any], op: dict[str, Any], where: str
    ) -> tuple[m.CustomBinding, ...]:
        """Read ``x-codapact-protocol`` from the document, path item, and operation.

        Each level is ``false`` (no custom protocol from here down), a protocol name, or
        a mapping with an optional ``name`` whose other keys are handler options. Nearer
        levels override keys from outer ones.
        """
        merged: dict[str, Any] | None = None
        for level, source in (("", self.doc), ("path item", item), ("operation", op)):
            if PROTOCOL_KEY not in source:
                continue
            raw = source[PROTOCOL_KEY]
            label = f"{where}.{PROTOCOL_KEY}" if level else PROTOCOL_KEY
            if raw is False or raw is None:
                merged = None
            elif isinstance(raw, str):
                merged = {**(merged or {}), "name": raw}
            elif isinstance(raw, dict):
                merged = {**(merged or {}), **raw}
            else:
                raise ContractError(f"{label} must be false, a protocol name, or a mapping")
        if merged is None:
            return ()
        name = merged.pop("name", None)
        if not isinstance(name, str) or not name:
            raise ContractError(f"{where}.{PROTOCOL_KEY} needs a protocol 'name'")
        return (m.CustomBinding(name, merged or None),)

    def pick_content(self, content: Any, where: str) -> tuple[str | None, Any]:
        if not isinstance(content, dict) or not content:
            return None, None
        # Compared without parameters, spaces, or case, as the runtimes do.
        plain = {media: str(media).split(";")[0].strip().lower() for media in content}
        for media, entry in content.items():
            if JSON_MEDIA.match(plain[media]):
                return media, (entry or {}).get("schema", {})
        for media in content:
            if plain[media].startswith("text/"):
                return media, {"type": "string"}
            if plain[media] == "application/octet-stream":
                return media, {"type": "string", "format": "binary"}
        if "*/*" in content:
            # Any media type: a schema with structure is JSON, anything else raw bytes.
            schema = (content["*/*"] or {}).get("schema", {})
            resolved = self.deref(schema, where) if isinstance(schema, dict) else schema
            if resolved in ({}, True, None) or _is_binary(resolved):
                return "application/octet-stream", {"type": "string", "format": "binary"}
            if isinstance(resolved, dict) and resolved.get("type") == "string":
                return "text/plain", {"type": "string"}
            return "application/json", schema
        return None, None

    def pick_request_content(self, content: Any, where: str) -> tuple[str | None, Any]:
        """Choose how to send a request body: JSON, then forms, then binary or text.

        ``*/*`` accepts anything: a schema without structure (or a binary string) is sent
        as raw bytes, anything else as JSON.
        """
        if not isinstance(content, dict) or not content:
            return None, None
        entries = {str(media).lower(): (entry or {}) for media, entry in content.items()}

        def schema_of(media: str) -> Any:
            entry = entries[media]
            return entry.get("schema", {}) if isinstance(entry, dict) else {}

        for media in entries:
            if JSON_MEDIA.match(media):
                return media, schema_of(media)
        for form in FORM_MEDIA:
            if form in entries:
                schema = schema_of(form)
                resolved = self.deref(schema, where) if isinstance(schema, dict) else schema
                if _is_binary(resolved) or _is_object(resolved):
                    return form, schema
                items = resolved.get("items") if _is_array(resolved) else None
                items = self.deref(items, where) if isinstance(items, dict) else items
                if form == "multipart/form-data" and (_is_binary(items) or _is_object(items)):
                    # A bare list of parts names no field; these are files (servers often
                    # describe them with their own file type) sent as repeated ``file`` parts.
                    return form, {"type": "array", "items": {"type": "string", "format": "binary"}}
        for media in entries:
            if media.startswith("text/"):
                return media, {"type": "string"}
        for media in entries:
            if media in FORM_MEDIA or media == "*/*":
                continue
            if re.fullmatch(r"[\w.+-]+/[\w.+-]+", media):
                return media, {"type": "string", "format": "binary"}
        if "*/*" in entries:
            schema = schema_of("*/*")
            if schema in ({}, True, None) or _is_binary(schema):
                return "application/octet-stream", {"type": "string", "format": "binary"}
            return "application/json", schema
        return None, None

    def responses(
        self, raw: Any, type_base: str, where: str
    ) -> tuple[t.TypeExpr | None, tuple[m.ErrorCase, ...], tuple[m.HttpResponse, ...]]:
        if not isinstance(raw, dict):
            raise ContractError(f"{where}.responses must be an object")
        result: t.TypeExpr | None = None
        errors: list[m.ErrorCase] = []
        bound: list[m.HttpResponse] = []
        for status in sorted(raw, key=str):
            response = self.deref(raw[status], f"{where}.responses.{status}")
            rwhere = f"{where}.responses.{status}"
            content = response.get("content") if isinstance(response, dict) else None
            media, schema = self.pick_content(content or {}, rwhere)
            if content and media is None and str(status).startswith("2"):
                # A file: an image, PDF, archive, or XML. An error body like this stays
                # undeclared instead, and the runtime then shows it as the server's reason.
                media = next((m for m in content if FILE_MEDIA.match(str(m))), None)
                if media is None:
                    self.unsupported("response media type is not supported", rwhere)
                schema = {"type": "string", "format": "binary"}
            if str(status).startswith("2"):
                if media is not None:
                    expr = self.expr(schema, type_base + "Response", rwhere)
                    if result is not None and expr != result:
                        self.diagnostics.warning(
                            "openapi.multiple-results",
                            "several success schemas; the first is used",
                            rwhere,
                        )
                    else:
                        result = expr
                bound.append(m.HttpResponse(str(status), "result", media))
            else:
                error_name = _error_name(str(status))
                expr = (
                    self.expr(schema, type_base + Name.parse(error_name).pascal, rwhere)
                    if media is not None
                    else None
                )
                errors.append(m.ErrorCase(error_name, expr, str(response.get("description", ""))))
                bound.append(m.HttpResponse(str(status), error_name, media))
        return result, tuple(errors), tuple(bound)

    # ----------------------------------------------------------------- schemas
    def define_component(self, raw: str) -> None:
        """Translate component ``raw``, keeping its errors with it (for ``select``)."""
        name = self.component_names[raw]
        schema = self.doc["components"]["schemas"][raw]
        if self.defining:
            # translated on demand for another component, which may copy its fields
            self.depends.setdefault(self.defining[-1], set()).add(name)
        mark = len(self.diagnostics.items)
        self.defining.append(name)
        try:
            self.define(name, schema, f"components.schemas.{raw}")
        except Unsupported:
            self.add(t.Alias(name, t.Primitive(t.ScalarKind.ANY)))
        finally:
            self.defining.pop()
        if self.keep is not None:
            # Held back until we know whether a selected operation uses the schema.
            added = self.diagnostics.items[mark:]
            errors = [d for d in added if d.severity is Severity.ERROR]
            if errors:
                self.component_errors[name] = errors
                del self.diagnostics.items[mark:]
                self.diagnostics.extend(d for d in added if d.severity is not Severity.ERROR)

    def define(self, name: str, schema: Any, where: str) -> t.Ref:
        """Translate a schema into a named definition."""
        self.pending.add(name)
        try:
            expr = self.structural(schema, name, where, named=True)
        except Unsupported:
            self.pending.discard(name)
            raise
        if isinstance(expr, t.Nullable) and expr.inner == t.Ref(name):
            self.diagnostics.info(
                "openapi.nullable-definition",
                "nullability on a named schema is applied at each reference to it",
                where,
            )
            return t.Ref(name)
        if isinstance(expr, t.Ref) and expr.name == name:
            return expr
        return self.add(t.Alias(name, expr, _docs(schema)))

    def expr(self, schema: Any, hint: str, where: str) -> t.TypeExpr:
        """Translate a schema used in place; complex shapes are hoisted and named."""
        try:
            return self.structural(schema, hint, where, named=False)
        except Unsupported:
            return t.Primitive(t.ScalarKind.ANY)

    def check_keywords(self, schema: dict[str, Any], where: str) -> None:
        """Reject schema keywords the model cannot represent."""
        unknown = {k for k in schema if not k.startswith("x-")} - (
            SCHEMA_KEYS_SUPPORTED | SCHEMA_KEYS_IGNORED
        )
        if unknown:
            self.unsupported(f"schema keywords {sorted(unknown)} are not supported", where)

    def structural(self, schema: Any, hint: str, where: str, *, named: bool) -> t.TypeExpr:
        if schema is True or schema == {}:
            return t.Primitive(t.ScalarKind.ANY)
        if not isinstance(schema, dict):
            raise ContractError(f"{where}: schema must be an object")
        if "$ref" in schema:
            return self.reference(schema, hint, where)
        self.check_keywords(schema, where)
        raw_type = schema.get("type")
        types_listed = raw_type if isinstance(raw_type, list) else [raw_type] if raw_type else []
        nullable = bool(schema.get("nullable")) or "null" in types_listed
        concrete = [x for x in types_listed if x != "null"]
        expr = self.shape(schema, concrete, hint, where, named=named)
        return t.Nullable(expr) if nullable and not isinstance(expr, t.Nullable) else expr

    def reference(self, schema: dict[str, Any], hint: str, where: str) -> t.TypeExpr:
        ref = schema["$ref"]
        prefix = "/components/schemas/"
        fragment = _fragment(ref)
        if (
            fragment is not None
            and fragment.startswith(prefix)
            and "/" not in fragment[len(prefix) :]
        ):
            raw = fragment[len(prefix) :].replace("~1", "/").replace("~0", "~")
            if raw not in self.component_names:
                raise ContractError(f"{where}: unresolved reference {ref!r}")
            target: t.TypeExpr = t.Ref(self.component_names[raw])
            if raw in self.nullable_components:
                # The named definition is the non-null type; nullability is part of the
                # component's contract, so every reference to it carries it.
                target = t.Nullable(target)
        else:
            target = self.structural(self.pointer(str(ref), where), hint, where, named=False)
        siblings = {k for k in schema if k != "$ref" and not k.startswith("x-")}
        siblings -= SCHEMA_KEYS_IGNORED
        if not siblings:
            return target
        if self.v31:
            return self.refined(schema, target, siblings, hint, where)
        # OpenAPI 3.0 ignores every keyword next to $ref; ``nullable`` is honoured anyway,
        # since 3.0 has no other way to make a reference nullable.
        if schema.get("nullable") is True and not isinstance(target, t.Nullable):
            target = t.Nullable(target)
        if dropped := siblings - {"nullable"}:
            self.diagnostics.warning(
                "openapi.ref-siblings-ignored",
                f"OpenAPI 3.0 ignores keywords next to $ref: {sorted(dropped)}",
                where,
            )
        return target

    def refined(
        self, schema: dict[str, Any], target: t.TypeExpr, siblings: set[str], hint: str, where: str
    ) -> t.TypeExpr:
        """Apply OpenAPI 3.1 keywords written next to ``$ref`` (JSON Schema 2020-12).

        A value must match the reference and its siblings. When the reference leads
        (through plain scalar refinements) to a plain scalar, the siblings' ``type``,
        ``format`` and bounds narrow an inline copy of it; ``format: password`` from any
        step is kept, so masking survives. Anything else is a warning and the reference
        is kept as it is (never a fallback to any, never a named type), except a
        ``format: password`` that cannot be applied: that is an error in strict mode,
        since the value would not be masked.
        """
        result = t.Nullable(target) if schema.get("nullable") is True else target
        if isinstance(result, t.Nullable) and isinstance(result.inner, t.Nullable):
            result = result.inner
        base = self.scalar_base(schema["$ref"], where)
        types = _intersect_types(
            None if base is None else _types_of(base), _types_of(schema, legacy_null=False)
        )
        scalar = base is not None and _is_scalar_types(types)
        # A bare ``type`` that restates the target (an enum's, a record's) needs no copy.
        # Restatement is judged against the effective target: the folded scalar, or the
        # schema the reference names directly (so an alias's own nullability counts).
        final = base if base is not None else self.direct_target(schema["$ref"])

        def restated(key: str) -> bool:
            if key == "format" and schema[key] == PASSWORD:
                # a plain scalar target says so itself; for anything else, whether it is
                # masked is checked on its translation, at the end (check_secrets)
                return base is None or bool(base.get(_SECRET))
            return final is not None and _restates(final, schema, key)

        applicable = {k for k in siblings & (_SCALAR_SIBLINGS | {"type"}) if not restated(k)}
        skipped = siblings - (_SCALAR_SIBLINGS | {"type", "nullable"})
        if scalar:
            skipped -= _NO_OP_ON_SCALARS  # object/array keywords say nothing about a scalar
        if base is None or skipped & _NO_OP_ON_SCALARS:
            narrowed = None  # object or array keywords that would have to apply
        else:
            narrowed = self.narrowed(base, schema, hint, where) if applicable else result
        if applicable and narrowed is None:
            skipped |= applicable
        elif narrowed is not None:
            result = narrowed
        if skipped:
            self.diagnostics.warning(
                "openapi.ref-siblings-ignored",
                f"keywords next to $ref that codapact cannot apply: {sorted(skipped)}",
                where,
            )
        # A password asked for here must hold on the type the reference became; checked
        # once every component is translated (see check_secrets).
        owner = self.defining[-1:]
        if schema.get("format") == PASSWORD:
            self.secret_checks.append((result, where, owner, None))
        properties = schema.get("properties") if "properties" in skipped else None
        if isinstance(properties, dict):
            for wire, prop in properties.items():
                if self.mentions_password(prop):  # must hold on that field of the target
                    self.secret_checks.append((result, f"{where}.properties.{wire}", owner, wire))
        dropped = skipped - _LITERAL_KEYWORDS - {"properties", "$defs", "definitions"}
        if any(self.mentions_password(schema[k]) for k in dropped):
            # anywhere else codapact cannot say which value it would have masked
            self.secret_checks.append((None, where, owner, None))
        return result

    def mentions_password(self, node: Any) -> bool:
        """Whether a dropped schema marks anything ``format: password``.

        Local references are followed (once each). Literal values and unreferenced
        definitions are not schemas that apply; property names are data, not keywords.
        """
        seen: set[str] = set()
        pending = [node]
        while pending:
            item = pending.pop()
            if isinstance(item, list):
                pending.extend(item)
            elif isinstance(item, dict):
                if item.get("format") == PASSWORD:
                    return True
                ref = item.get("$ref")
                if isinstance(ref, str) and ref not in seen and _fragment(ref) is not None:
                    seen.add(ref)
                    with contextlib.suppress(ContractError, Unsupported):
                        # a dangling reference in a dropped subtree marks nothing
                        pending.append(self.pointer(ref, ""))
                for key, value in item.items():
                    if key in _SCHEMA_MAPS and isinstance(value, dict):
                        pending.extend(value.values())  # names are data; every value a schema
                    elif key not in _LITERAL_KEYWORDS and key not in ("$defs", "definitions"):
                        pending.append(value)
        return False

    def check_secrets(self) -> None:
        """Report each ``format: password`` next to ``$ref`` that the translation lost."""
        for expr, where, owner, field in self.secret_checks:
            if expr is not None and self.secret_holds(expr, field):
                continue
            message = (
                "format: password next to $ref is not applied; the value is not masked in traces"
            )
            if not self.strict:
                self.diagnostics.warning("openapi.ref-siblings-ignored", message, where)
                continue
            error = Diagnostic(Severity.ERROR, "openapi.unsupported", message, where)
            if owner and self.keep is not None:
                self.component_errors.setdefault(owner[0], []).append(error)
            else:
                self.diagnostics.extend([error])

    def secret_holds(self, expr: t.TypeExpr, field: str | None) -> bool:
        """Whether ``expr`` (or its field ``field``, in every record it may be) is masked."""
        if field is None:
            return _masks(self.definitions, expr, anywhere=False)
        records = [r for r in _records(self.definitions, expr)]
        found = [f for r in records for f in r.fields if f.wire == field]
        return (
            bool(records)
            and len(found) == len(records)
            and all(_masks(self.definitions, f.type, anywhere=True) for f in found)
        )

    def direct_target(self, ref: Any) -> dict[str, Any] | None:
        if _fragment(ref) is None:  # pragma: no cover - non-local references stop earlier
            return None
        try:
            node = self.pointer(ref, "")
        except (ContractError, Unsupported):  # pragma: no cover - already resolved
            return None
        return node if isinstance(node, dict) else None

    def scalar_base(self, ref: Any, where: str) -> dict[str, Any] | None:
        """The plain scalar schema ``ref`` stands for, folding refinements on the way.

        ``None`` when the chain meets anything but plain scalar refinements, a cycle,
        or a reference codapact cannot follow.
        Results are cached per reference, and folding reports
        nothing: each step's conflicts are reported where that step is translated.
        """
        key = str(ref)
        if key not in self.scalar_bases:
            self.scalar_bases[key] = self.fold(ref, where)
        return self.scalar_bases[key][1]

    def fold(self, ref: Any, where: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        seen: set[str] = set()
        steps: list[dict[str, Any]] = []
        via: list[str] = []  # the reference each step was reached through
        node: Any = {"$ref": ref}
        final: dict[str, Any] | None = None
        base: dict[str, Any] | None = None
        previous = ""
        while True:
            ref = node["$ref"]
            if seen:
                steps.append(node)
                via.append(previous)
                if str(ref) in self.scalar_bases:  # the rest of the chain is folded already
                    final, base = self.scalar_bases[str(ref)]
                    break
            if ref in seen or _fragment(ref) is None:
                return None, None
            seen.add(ref)
            previous = str(ref)
            try:
                node = self.pointer(ref, where)
            except (ContractError, Unsupported):  # pragma: no cover - already resolved
                return None, None
            if not (isinstance(node, dict) and "$ref" in node):
                node = {} if node is True else node
                final = node if isinstance(node, dict) else None
                base = _scalar_part(final) if final is not None and _plain_scalar(final) else None
                break
        for step, reached in zip(reversed(steps), reversed(via), strict=True):
            base = self.fold_step(base, step, where)
            # each suffix of the chain is a reference of its own: cache it too, so a
            # chain declared in reverse order is still folded once
            self.scalar_bases.setdefault(reached, (final, base))
        return final, base

    def fold_step(
        self, base: dict[str, Any] | None, step: dict[str, Any], where: str
    ) -> dict[str, Any] | None:
        """``base`` refined by one alias in a chain (``None``: the chain is not plain)."""
        if base is None:
            return None
        keys = {k for k in step if k != "$ref" and not k.startswith("x-")}
        keys -= SCHEMA_KEYS_IGNORED
        keys = {k for k in keys if not _restates(base, step, k)}
        if _is_scalar_types(_intersect_types(_types_of(base), _types_of(step, legacy_null=False))):
            keys -= _NO_OP_ON_SCALARS
        if not keys:
            return base  # a plain alias, or one that restates what is folded so far
        if keys - _SCALAR_SIBLINGS - {"type", "nullable"}:
            return None
        return self.combine(base, step, where, report=False)

    def combine(
        self, base: dict[str, Any], schema: Mapping[str, Any], where: str, *, report: bool = True
    ) -> dict[str, Any] | None:
        """The plain scalar schema a value matching ``base`` and ``schema`` has."""
        types = _intersect_types(_types_of(base), _types_of(schema, legacy_null=False))
        if schema.get("nullable") is True and types is not None:
            types |= {"null"}  # 3.0-style nullable next to $ref has always added null
        if types is not None and (len(types - {"null"}) != 1 or not _is_scalar_types(types)):
            return None  # never, null only, a union or a container: nothing plain to narrow
        schema = dict(schema)
        bounds = set(schema) & (_SCALAR_SIBLINGS - {"format"})
        if types is None and bounds and "format" not in schema:
            return None  # only bounds, which any cannot say how to apply
        if types is None and bounds:
            # bounds bind only some JSON types and any cannot say which: report them,
            # but keep what can still apply (a password marker above all)
            if report:
                self.diagnostics.warning(
                    "openapi.ref-siblings-ignored",
                    f"keywords next to $ref that codapact cannot apply: {sorted(bounds)}",
                    where,
                )
            for key in bounds:
                schema.pop(key)
        merged = _scalar_part(base)
        merged.pop("nullable", None)  # folded into ``types``
        mine, theirs = _constraints(base), _constraints(schema)
        if report and mine.pattern and theirs.pattern and mine.pattern != theirs.pattern:
            self.diagnostics.warning(
                "openapi.ref-siblings-ignored",
                "two different patterns apply next to $ref; codapact keeps the referenced one",
                where,
            )
        tight = _tighter(mine, theirs)
        for key, value in (
            ("minimum", tight.minimum),
            ("maximum", tight.maximum),
            ("minLength", tight.min_length),
            ("maxLength", tight.max_length),
            ("pattern", tight.pattern),
        ):
            if value is not None:
                merged[key] = value
        mine_fmt, their_fmt = base.get("format"), schema.get("format")
        if PASSWORD in (mine_fmt, their_fmt, merged.get(_SECRET)):
            merged[_SECRET] = True
        mine_fmt = None if mine_fmt == PASSWORD else mine_fmt
        their_fmt = None if their_fmt == PASSWORD or not isinstance(their_fmt, str) else their_fmt
        if report and mine_fmt and their_fmt and mine_fmt != their_fmt:
            self.diagnostics.warning(
                "openapi.ref-siblings-ignored",
                f"format {their_fmt!r} next to $ref conflicts with {mine_fmt!r}; "
                "codapact keeps the referenced one",
                where,
            )
        merged.pop("format", None)
        if fmt := mine_fmt or their_fmt:
            merged["format"] = fmt
        if types is not None:
            merged["type"] = sorted(types)
        return merged

    def narrowed(
        self, base: dict[str, Any], schema: dict[str, Any], hint: str, where: str
    ) -> t.TypeExpr | None:
        """The intersection of a plain scalar ``base`` and ``schema``'s siblings."""
        merged = self.combine(base, schema, where)
        if merged is None:
            return None
        secret = merged.pop(_SECRET, False)
        expr = self.structural(merged, hint, where, named=False)
        return _marked(expr) if secret else expr

    def shape(
        self, schema: dict[str, Any], concrete: list[str], hint: str, where: str, *, named: bool
    ) -> t.TypeExpr:
        if "const" in schema:
            return t.Literal(schema["const"])
        if "allOf" in schema:
            return self.all_of(schema, hint, where, named=named)
        for key in ("oneOf", "anyOf"):
            if key in schema and schema.get("properties") and _only_requires(schema[key]):
                # ``anyOf: [{required: [line]}, {required: [title]}]`` is no choice between
                # shapes: the object is one record that needs one of those fields.
                rest = {k: v for k, v in schema.items() if k != key}
                expr = self.shape(rest, concrete, hint, where, named=named)
                other = rest.get("anyOf")
                if other is not None and not _only_requires(other):
                    return expr  # a choice of shapes, maybe a shared one: not ours to change
                return self.needing(expr, schema, schema[key])
            if key in schema:
                return self.union(schema, key, hint, where, named=named)
        if "enum" in schema:
            return self.enum(schema, hint, where, named=named)
        if len(concrete) > 1:
            variants = tuple(
                t.Variant(
                    self.shape({**schema, "type": c}, [c], hint + c.title(), where, named=False)
                )
                for c in concrete
            )
            name = hint if named else self.unique_name(hint)
            return self.add(t.Union(name, variants, docs=_docs(schema)))
        kind = concrete[0] if concrete else _infer_type(schema)
        constraints = _constraints(schema)
        match kind:
            case "object":
                return self.object(schema, hint, where, named=named)
            case "array":
                items = schema.get("items", {})
                return t.ListOf(self.expr(items, hint + "Item", f"{where}.items"), constraints)
            case "string":
                fmt = schema.get("format")
                scalar = _STRING_FORMATS.get(fmt, t.ScalarKind.STRING)
                return t.Primitive(scalar, fmt, constraints)
            case "integer":
                return t.Primitive(t.ScalarKind.INTEGER, schema.get("format"), constraints)
            case "number":
                return t.Primitive(t.ScalarKind.FLOAT, schema.get("format"), constraints)
            case "boolean":
                fmt = PASSWORD if schema.get("format") == PASSWORD else None
                return t.Primitive(t.ScalarKind.BOOLEAN, fmt)
            case None:
                # an untyped secret is still a secret
                fmt = PASSWORD if schema.get("format") == PASSWORD else None
                return t.Primitive(t.ScalarKind.ANY, fmt)
        raise ContractError(f"{where}: unknown schema type {kind!r}")

    def needing(
        self, expr: t.TypeExpr, schema: dict[str, Any], alternatives: list[dict[str, Any]]
    ) -> t.TypeExpr:
        """Record on ``expr`` that one of ``alternatives`` (lists of fields) must be there.

        "a and b, or c" becomes "a or c" and "b or c": groups that each need one member.
        """
        record = self.definitions.get(expr.name) if isinstance(expr, t.Ref) else None
        sets = [part["required"] for part in alternatives]
        if not isinstance(record, t.Record) or math.prod(map(len, sets)) > MAX_GROUPS:
            return expr
        groups = {*_wire_groups(record), *map(frozenset, itertools.product(*sets))}
        self.definitions[record.name] = dataclasses.replace(
            record, requires_one_of=_open_groups(groups, record.fields)
        )
        return expr

    def object(self, schema: dict[str, Any], hint: str, where: str, *, named: bool) -> t.TypeExpr:
        properties = schema.get("properties") or {}
        additional = schema.get("additionalProperties", True)
        if not properties:
            if isinstance(additional, dict) and additional:
                return t.MapOf(self.expr(additional, hint + "Value", where))
            return t.MapOf(t.Primitive(t.ScalarKind.ANY))
        name = hint if named else self.unique_name(hint)
        self.pending.add(name)
        fields = self.fields(schema, name, where)
        extra: t.TypeExpr | None = None
        if isinstance(additional, dict) and additional:
            extra = self.expr(additional, name + "Value", where)
        return self.add(
            t.Record(name, tuple(fields), _docs(schema), extra, closed=additional is False)
        )

    def fields(self, schema: dict[str, Any], name: str, where: str) -> list[t.Field]:
        """Translate ``properties``; nested shapes are named after ``name``."""
        properties = schema.get("properties") or {}
        required = set(schema.get("required", []))
        fields = []
        taken: set[str] = set()
        for wire, prop in properties.items():
            field_name = self.distinct(_identifier(wire), taken, f"{where}.properties.{wire}")
            prop_hint = name + Name.parse(field_name).pascal
            fields.append(
                t.Field(
                    field_name,
                    self.expr(prop, prop_hint, f"{where}.properties.{wire}"),
                    required=wire in required,
                    wire_name=None if field_name == wire else wire,
                    docs=_docs(prop),
                    deprecated=bool(isinstance(prop, dict) and prop.get("deprecated", False)),
                    default=_default(prop),
                )
            )
        return fields

    def enum(self, schema: dict[str, Any], hint: str, where: str, *, named: bool) -> t.TypeExpr:
        values = [v for v in schema["enum"] if v is not None]
        nullable = len(values) != len(schema["enum"])
        declared = schema.get("type")
        if values and all(isinstance(v, bool) for v in values):
            # ``[true, false]`` is a boolean; ``[true]`` is that one constant.
            expr: t.TypeExpr = (
                t.Literal(values[0]) if len(set(values)) == 1 else t.Primitive(t.ScalarKind.BOOLEAN)
            )
            return t.Nullable(expr) if nullable else expr
        if declared == "string" and not all(isinstance(v, str) for v in values):
            # A string enum with a stray non-string value (often a YAML ``on`` that a
            # YAML 1.1 tool turned into ``true``) keeps the value's JSON spelling.
            self.diagnostics.warning(
                "openapi.enum-coerced", "non-string enum values are treated as strings", where
            )
            values = [json.dumps(v) if not isinstance(v, str) else v for v in values]
        if (
            values
            and declared == "number"
            and all(isinstance(v, int | float) and not isinstance(v, bool) for v in values)
        ):
            self.diagnostics.info(
                "openapi.enum-number",
                "number enums are plain numbers; values are not checked",
                where,
            )
            number = t.Primitive(t.ScalarKind.FLOAT, schema.get("format"))
            return t.Nullable(number) if nullable else number
        if not values and nullable:
            # ``enum: [null]``: the value is always null
            return t.Literal(None)
        if not values or not all(
            isinstance(v, str | int) and not isinstance(v, bool) for v in values
        ):
            self.unsupported("enums must contain strings or integers", where)
        members = []
        seen: set[str] = set()
        for value in values:
            try:
                member = Name.parse(str(value)).snake
            except ValueError:
                member = "value"
            if member[0].isdigit():
                member = f"v{member}"
            while member in seen:
                member += "_"
            seen.add(member)
            members.append(t.EnumValue(member, value))
        name = hint if named else self.unique_name(hint)
        ref = self.add(t.Enum(name, tuple(members), _docs(schema)))
        return t.Nullable(ref) if nullable else ref

    def all_of(self, schema: dict[str, Any], hint: str, where: str, *, named: bool) -> t.TypeExpr:
        parts = schema["allOf"]
        # ``nullable`` and an object/null ``type`` are applied by ``structural``; they are
        # not an extra member to merge.
        handled = {"allOf", "nullable", *SCHEMA_KEYS_IGNORED}
        if _object_or_null_type(schema.get("type")):
            handled.add("type")
        rest = {k: v for k, v in schema.items() if k not in handled}
        if len(parts) == 1 and not rest:
            return self.structural(parts[0], hint, where, named=named)
        fields: dict[str, t.Field] = {}
        overlay_required: set[str] = set()
        groups: set[frozenset[str]] = set()
        name = hint if named else self.unique_name(hint)
        self.pending.add(name)
        for index, part in enumerate([*parts, rest] if rest else parts):
            if _is_required_overlay(part):
                # ``{required: [...]}`` without properties tightens fields from other members.
                overlay_required.update(part["required"])
                continue
            if _is_plain_object(part):
                # Inline object members merge directly; they never become public types.
                self.check_keywords(part, f"{where}.allOf[{index}]")
                for f in self.fields(part, name, f"{where}.allOf[{index}]"):
                    fields[f.wire] = f
                continue
            expr = self.structural(part, f"{name}Part{index}", where, named=False)
            record = self.resolve_record(expr)
            if record is None:
                self.unsupported("allOf members must all be objects", where)
                raise AssertionError  # pragma: no cover - unsupported always raises
            groups |= _wire_groups(record)
            for f in record.fields:
                # Members are merged by wire name; a later member overrides an earlier one.
                fields[f.wire] = f
        taken: set[str] = set()
        for wire, f in fields.items():
            unique = self.distinct(f.name, taken, f"{where}.allOf.{wire}")
            if unique != f.name:
                fields[wire] = dataclasses.replace(f, name=unique, wire_name=wire)
        by_wire = {wire: wire for wire in fields}
        for wire in sorted(overlay_required):
            if wire not in by_wire:
                self.unsupported(f"allOf requires {wire!r}, which no member declares", where)
                raise AssertionError  # pragma: no cover - unsupported always raises
            key = by_wire[wire]
            fields[key] = dataclasses.replace(fields[key], required=True)
        merged = tuple(fields.values())
        return self.add(
            t.Record(name, merged, _docs(schema), requires_one_of=_open_groups(groups, merged))
        )

    def resolve_record(self, expr: t.TypeExpr) -> t.Record | None:
        if isinstance(expr, t.Nullable):
            expr = expr.inner
        seen: set[str] = set()
        while isinstance(expr, t.Ref):
            if expr.name in seen:
                return None  # an alias cycle names no record
            seen.add(expr.name)
            if self.defining and expr.name != self.defining[-1]:
                # whoever copies this record's fields depends on it, however ordered
                self.depends.setdefault(self.defining[-1], set()).add(expr.name)
            definition = self.definitions.get(expr.name)
            if definition is None:
                raw = next((k for k, v in self.component_names.items() if v == expr.name), None)
                if raw is None or expr.name in self.pending:
                    return None
                self.define_component(raw)
                definition = self.definitions[expr.name]
            if isinstance(definition, t.Record):
                return definition
            if isinstance(definition, t.Alias):
                expr = definition.target
                continue
            return None
        if isinstance(expr, t.MapOf):
            return t.Record("_", ())
        return None

    def union(
        self, schema: dict[str, Any], key: str, hint: str, where: str, *, named: bool
    ) -> t.TypeExpr:
        members = schema[key]
        non_null = [s for s in members if not (isinstance(s, dict) and s.get("type") == "null")]
        nullable = len(non_null) != len(members)
        discriminator = schema.get("discriminator") or {}
        mapping = {_same_document(v): k for k, v in (discriminator.get("mapping") or {}).items()}
        name = hint if named else self.unique_name(hint)
        self.pending.add(name)
        variants = []
        for index, member in enumerate(non_null):
            expr = self.structural(member, f"{name}Option{index + 1}", where, named=False)
            tag = None
            if discriminator and isinstance(member, dict) and "$ref" in member:
                ref = member["$ref"]
                fragment = _fragment(ref) or str(ref)
                implicit = fragment.rsplit("/", 1)[-1].replace("~1", "/").replace("~0", "~")
                tag = mapping.get(_same_document(ref), implicit)
            variants.append(t.Variant(expr, tag))
        if len(variants) == 1:
            self.pending.discard(name)
            return t.Nullable(variants[0].type) if nullable else variants[0].type
        ref = self.add(
            t.Union(name, tuple(variants), discriminator.get("propertyName"), _docs(schema))
        )
        return t.Nullable(ref) if nullable else ref


def _admits_null(schema: Any) -> bool:
    """Whether a component schema itself declares ``null`` as a valid value."""
    if not isinstance(schema, dict) or "$ref" in schema:
        return False
    raw_type = schema.get("type")
    if schema.get("nullable") is True or raw_type == "null":
        return True
    if isinstance(raw_type, list) and "null" in raw_type:
        return True
    enum = schema.get("enum")
    return isinstance(enum, list) and None in enum


def _object_or_null_type(raw_type: Any) -> bool:
    types = raw_type if isinstance(raw_type, list) else [raw_type]
    return bool(types) and all(x in {"object", "null"} for x in types)


def _is_plain_object(part: Any) -> bool:
    if not isinstance(part, dict) or not part.get("properties"):
        return False
    if part.get("additionalProperties") not in (None, True, False):
        return False
    structural = {"$ref", "allOf", "oneOf", "anyOf", "enum", "const", "nullable"}
    return not (set(part) & structural) and part.get("type", "object") == "object"


def _is_required_overlay(part: Any) -> bool:
    if not isinstance(part, dict) or not isinstance(part.get("required"), list):
        return False
    keys = set(part) - SCHEMA_KEYS_IGNORED - {"required"}
    return not keys or (keys == {"type"} and part["type"] == "object")


def _only_requires(members: Any) -> bool:
    """Whether every alternative only says which fields must be there."""
    return isinstance(members, list) and bool(members) and all(map(_is_required_overlay, members))


def _wire_groups(record: t.Record) -> set[frozenset[str]]:
    """Return the ``requires_one_of`` groups of ``record`` by wire name."""
    wire = {f.name: f.wire for f in record.fields}
    return {frozenset(wire[name] for name in group) for group in record.requires_one_of}


def _open_groups(
    groups: set[frozenset[str]], fields: tuple[t.Field, ...]
) -> tuple[tuple[str, ...], ...]:
    """Return the groups that ``fields`` leave open, by field name, without implied ones."""
    required = {f.wire for f in fields if f.required}
    declared = {f.wire for f in fields}
    left = {g for g in groups if g <= declared and not g & required}
    smallest = [g for g in left if not any(other < g for other in left)]
    return tuple(sorted(tuple(f.name for f in fields if f.wire in g) for g in smallest))


MAX_GROUPS = 64
"""Above this many combinations, alternatives of required fields are left to the API."""


def _infer_type(schema: Mapping[str, Any]) -> str | None:
    if "properties" in schema or "additionalProperties" in schema:
        return "object"
    if "items" in schema:
        return "array"
    return None


PASSWORD = "password"  # noqa: S105 - the OpenAPI format name, not a secret
_STRING_FORMATS = {
    "date": t.ScalarKind.DATE,
    "date-time": t.ScalarKind.DATETIME,
    "binary": t.ScalarKind.BYTES,
}
_SCALAR_SIBLINGS = {"format", "minimum", "maximum", "minLength", "maxLength", "pattern"}


_LITERAL_KEYWORDS = {"enum", "const", "default", "example", "examples"}
_SCHEMA_MAPS = {"properties", "patternProperties", "dependentSchemas"}


def _records(definitions: Mapping[str, t.TypeDef], expr: t.TypeExpr) -> list[t.Record]:
    """The records a value of ``expr`` may be (through aliases, nullables and unions)."""
    seen: set[str] = set()
    pending: list[Any] = [expr]
    found: list[t.Record] = []
    while pending:
        node = pending.pop()
        if isinstance(node, t.Ref):
            if node.name in seen:
                continue
            seen.add(node.name)
            node = definitions.get(node.name)
        match node:
            case t.Record():
                found.append(node)
            case t.Nullable(inner=inner) | t.Alias(target=inner):
                pending.append(inner)
            case t.Union():
                pending.extend(v.type for v in node.variants)
    return found


def _masks(definitions: Mapping[str, t.TypeDef], expr: t.TypeExpr, *, anywhere: bool) -> bool:
    """Whether values of ``expr`` are masked.

    Without ``anywhere`` the value itself must be (every union variant); with it, any part.
    """
    seen: set[str] = set()
    pending = [expr]
    found_all, found_any = True, False
    while pending:
        node: Any = pending.pop()
        if isinstance(node, t.Ref):
            if node.name in seen:
                continue
            seen.add(node.name)
            node = definitions.get(node.name)
        match node:
            case t.Primitive(format=fmt) if fmt == PASSWORD:
                if anywhere:
                    return True
                found_any = True
            case t.Nullable(inner=inner) | t.Alias(target=inner):
                pending.append(inner)
            case t.Union():
                pending.extend(v.type for v in node.variants)
            case t.Record() | t.ListOf() | t.MapOf() if anywhere:
                pending.extend(_parts(node))
            case _:
                found_all = False
    return found_all and found_any and not anywhere


def _parts(node: t.Record | t.ListOf | t.MapOf) -> list[t.TypeExpr]:
    if isinstance(node, t.Record):
        extra = [node.additional] if node.additional is not None else []
        return [f.type for f in node.fields] + extra
    return [node.item] if isinstance(node, t.ListOf) else [node.value]


def _same_document(ref: Any) -> Any:
    """A key that equal same-document references share, however they are encoded."""
    fragment = _fragment(ref)
    return ("#", fragment) if fragment is not None else ref


def _fragment(ref: Any) -> str | None:
    """The decoded JSON Pointer of a same-document ``$ref`` (``None`` for any other URI).

    Only a literal ``#`` starts the fragment; its contents are percent-decoded once,
    before JSON Pointer escapes apply (RFC 6901 section 6), so ``%2F`` separates tokens.
    """
    if not isinstance(ref, str) or not ref.startswith("#"):
        return None
    return urllib.parse.unquote(ref[1:])


_SCALAR_TYPES = {"string", "integer", "number", "boolean", "null"}
# Internal: a password marker carried through narrowing. A tuple, so no JSON key can be it.
_SECRET: Any = ("codapact", "secret")
_NO_OP_ON_SCALARS = {
    "properties",
    "required",
    "additionalProperties",
    "items",
    "minItems",
    "maxItems",
    "uniqueItems",
    "minProperties",
    "maxProperties",
}


def _is_scalar_types(types: set[str] | None) -> bool:
    return types is not None and types <= _SCALAR_TYPES


def _plain_scalar(node: Mapping[str, Any]) -> bool:
    """Whether ``node`` is a scalar schema narrowing can copy (no enum, union or nesting)."""
    keys = {k for k in node if not k.startswith("x-")} - SCHEMA_KEYS_IGNORED
    types = _types_of(node)
    if _is_scalar_types(types):
        keys -= _NO_OP_ON_SCALARS  # container keywords say nothing about a scalar
    if keys - _SCALAR_SIBLINGS - {"type", "nullable"}:
        return False
    return (types or set()) <= _SCALAR_TYPES


def _restates(base: Mapping[str, Any], schema: Mapping[str, Any], key: str) -> bool:
    """Whether sibling ``key`` adds nothing the referenced ``base`` does not already say."""
    if key == "type":
        have = _types_of(base)
        sibling = _types_of(schema, legacy_null=False)
        return have is not None and _intersect_types(have, sibling) == have
    return key in base and base[key] == schema[key]


def _scalar_part(node: Mapping[str, Any]) -> dict[str, Any]:
    """The keywords of a plain scalar schema that narrowing reads (secret marker folded)."""
    keep = _SCALAR_SIBLINGS | {"type", "nullable", _SECRET}
    part = {k: v for k, v in node.items() if k in keep}
    if part.get("format") == PASSWORD:
        part[_SECRET] = True
    return part


def _types_of(schema: Mapping[str, Any], *, legacy_null: bool = True) -> set[str] | None:
    """The JSON types ``schema`` admits; ``None`` admits every type."""
    raw = schema.get("type")
    if raw is None:
        return None
    types = {str(x) for x in (raw if isinstance(raw, list) else [raw])}
    if legacy_null and schema.get("nullable") is True:
        types.add("null")
    return types


def _intersect_types(a: set[str] | None, b: set[str] | None) -> set[str] | None:
    if a is None or b is None:
        both = b if a is None else a
        return None if both is None else _simplest(both)
    both = a & b
    if ("integer" in a and "number" in b) or ("number" in a and "integer" in b):
        both.add("integer")  # every integer is a number
    return _simplest(both)


def _simplest(types: set[str]) -> set[str]:
    """``types`` without ``integer`` when ``number`` (which includes it) is there."""
    return types - {"integer"} if "number" in types else set(types)


def _marked(expr: t.TypeExpr) -> t.TypeExpr:
    """``expr`` with the ``format: password`` marker (the scalar kind is kept)."""
    if isinstance(expr, t.Nullable):
        return t.Nullable(_marked(expr.inner))
    if isinstance(expr, t.Primitive):
        return t.Primitive(expr.scalar, PASSWORD, expr.constraints)
    return expr  # pragma: no cover - narrowed() only builds scalars


def _tighter(base: t.Constraints, extra: t.Constraints) -> t.Constraints:
    """Both sets of refinements hold: keep the tighter bound of each pair."""

    def pick(a: Any, b: Any, choose: Callable[[Any, Any], Any]) -> Any:
        return b if a is None else a if b is None else choose(a, b)

    return t.Constraints(
        minimum=pick(base.minimum, extra.minimum, max),
        maximum=pick(base.maximum, extra.maximum, min),
        min_length=pick(base.min_length, extra.min_length, max),
        max_length=pick(base.max_length, extra.max_length, min),
        pattern=base.pattern or extra.pattern,
    )


def _constraints(schema: Mapping[str, Any]) -> t.Constraints:
    def number(key: str) -> float | None:
        value = schema.get(key)
        return (
            float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None
        )

    def integer(key: str) -> int | None:
        value = schema.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    pattern = schema.get("pattern")
    return t.Constraints(
        minimum=number("minimum"),
        maximum=number("maximum"),
        min_length=integer("minLength"),
        max_length=integer("maxLength"),
        pattern=pattern if isinstance(pattern, str) else None,
        min_items=integer("minItems"),
        max_items=integer("maxItems"),
    )


def _docs(schema: Any) -> str:
    if not isinstance(schema, dict):
        return ""
    return str(schema.get("description") or schema.get("title") or "")


def _type_name(raw: str) -> str:
    try:
        name = Name.parse(raw).pascal
    except ValueError:
        name = "Type"
    return f"T{name}" if name[0].isdigit() else name


_SIGNS = {"+": "plus", "-": "minus"}


def _default(schema: Any) -> Any:
    """Return the schema's default, or ``None`` when it contradicts the schema's own enum.

    Some specs document the server's behaviour as a default (Confluence's label ``prefix``
    says ``"my, team"`` while allowing only ``my`` or ``team``); sending it would fail
    validation, so the server is left to apply its own default.
    """
    if not isinstance(schema, dict) or "default" not in schema:
        return None
    default = schema["default"]
    allowed = schema.get("enum")
    if isinstance(allowed, list) and default not in allowed:
        return None
    return default


def _identifier(raw: str) -> str:
    sign = _SIGNS.get(raw[:1], "") if raw[1:2].isdigit() else ""
    try:
        name = Name.parse(raw).snake
    except ValueError:
        name = "value"
    if sign:
        return f"{sign}_{name}"
    return f"n{name}" if name[0].isdigit() else name


def _derive_operation_name(method: str, path: str) -> str:
    words = [method]
    for segment in path.strip("/").split("/"):
        if not segment:
            continue
        if segment.startswith("{") and segment.endswith("}"):
            words += ["by", *Name.parse(segment[1:-1]).words]
        else:
            try:
                words += list(Name.parse(segment).words)
            except ValueError:
                continue
    return Name(tuple(words)).snake


def _error_name(status: str) -> str:
    if status == "default":
        return "default_error"
    if re.fullmatch(r"[1-5]XX", status, re.IGNORECASE):
        return {"4": "client_error", "5": "server_error"}.get(status[0], f"status_{status[0]}xx")
    try:
        return Name.parse(HTTPStatus(int(status)).phrase).snake
    except ValueError:
        return f"status_{status}"


_OPENAPI_FLOWS = {
    "clientCredentials": m.OAuthFlowKind.CLIENT_CREDENTIALS,
    "authorizationCode": m.OAuthFlowKind.AUTHORIZATION_CODE,
    "deviceAuthorization": m.OAuthFlowKind.DEVICE_CODE,
    "password": m.OAuthFlowKind.PASSWORD,
    "implicit": m.OAuthFlowKind.IMPLICIT,
}


def _oauth_flows(raw: Any) -> tuple[m.OAuthFlow, ...]:
    """Translate an OpenAPI ``flows`` object (3.2 adds ``deviceAuthorization``)."""
    if not isinstance(raw, dict):
        return ()
    flows = []
    for key, kind in _OPENAPI_FLOWS.items():
        flow = raw.get(key)
        if not isinstance(flow, dict):
            continue

        def text(field: str, source: dict[str, Any] = flow) -> str | None:
            value = source.get(field)
            return value if isinstance(value, str) and value else None

        scopes = flow.get("scopes")
        flows.append(
            m.OAuthFlow(
                kind,
                token_url=text("tokenUrl"),
                authorization_url=text("authorizationUrl"),
                device_authorization_url=text("deviceAuthorizationUrl"),
                refresh_url=text("refreshUrl"),
                scopes=tuple(sorted(scopes)) if isinstance(scopes, dict) else (),
            )
        )
    return tuple(flows)


def _is_binary(schema: Any) -> bool:
    return isinstance(schema, dict) and schema.get("format") == "binary"


def _is_array(schema: Any) -> bool:
    return isinstance(schema, dict) and schema.get("type") == "array"


def _is_object(schema: Any) -> bool:
    return isinstance(schema, dict) and (
        schema.get("type") == "object" or "properties" in schema or "$ref" in schema
    )
