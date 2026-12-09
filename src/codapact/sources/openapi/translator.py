"""OpenAPI 3.0/3.1 to semantic model.

Named component schemas stay named (``Ref``), so shared and recursive models
survive translation. Inline objects, enums, and unions are hoisted into named
definitions derived from their position (``GetPetResponse``, ``PetStatus``).
"""

from __future__ import annotations

import dataclasses
import json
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
        self.degraded: set[str] = set()  # components that fell back to any

    # ----------------------------------------------------------------- utilities
    def unsupported(self, message: str, where: str) -> None:
        if self.strict:
            self.diagnostics.error("openapi.unsupported", message, where)
        else:
            self.diagnostics.warning("openapi.degraded", message, where)
        raise Unsupported(message)

    def pointer(self, ref: str, where: str) -> Any:
        if not ref.startswith("#/"):
            self.unsupported("external references are not supported", where)
        node: Any = self.doc
        # A $ref is a URI: its fragment is percent-encoded before JSON Pointer escapes
        # apply (RFC 6901 section 6).
        for token in urllib.parse.unquote(ref[2:]).split("/"):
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
        component_errors: dict[str, list[Diagnostic]] = {}
        for raw, schema in schemas.items():
            name = self.component_names[raw]
            if name in self.definitions:
                continue
            mark = len(self.diagnostics.items)
            try:
                self.define(name, schema, f"components.schemas.{raw}")
            except Unsupported:
                self.degraded.add(name)
                self.add(t.Alias(name, t.Primitive(t.ScalarKind.ANY)))
            if self.keep is not None:
                # Held back until we know whether a selected operation uses the schema.
                added = self.diagnostics.items[mark:]
                errors = [d for d in added if d.severity is Severity.ERROR]
                if errors:
                    component_errors[name] = errors
                    del self.diagnostics.items[mark:]
                    self.diagnostics.extend(d for d in added if d.severity is not Severity.ERROR)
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
        reachable = reachable_types(api)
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
        for media, entry in content.items():
            if JSON_MEDIA.match(media):
                return media, (entry or {}).get("schema", {})
        for media in content:
            if media.startswith("text/"):
                return media, {"type": "string"}
            if media == "application/octet-stream":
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
            if content and media is None:
                self.unsupported("response media type is not supported", rwhere)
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
        prefix = "#/components/schemas/"
        # Percent-decoding comes first (RFC 6901 section 6): ``%2F`` is a separator.
        decoded = urllib.parse.unquote(ref) if isinstance(ref, str) else ref
        if (
            isinstance(decoded, str)
            and decoded.startswith(prefix)
            and "/" not in decoded[len(prefix) :]
        ):
            raw = decoded[len(prefix) :].replace("~1", "/").replace("~0", "~")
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

    def degrade(self, message: str, where: str) -> None:
        """Strict: fail the schema. Lenient: warn, and the caller carries on without it.

        Lenient callers keep the referenced type rather than falling back to any, so
        what that type carries (a ``format: password`` marker above all) survives.
        """
        if self.strict:
            self.unsupported(message, where)
        self.diagnostics.warning("openapi.degraded", message, where)

    def refined(
        self, schema: dict[str, Any], target: t.TypeExpr, siblings: set[str], hint: str, where: str
    ) -> t.TypeExpr:
        """Apply OpenAPI 3.1 keywords written next to ``$ref`` (JSON Schema 2020-12).

        A value must match the reference and its siblings, so the result is their
        intersection: scalar refinements give an inline copy of the referenced scalar with
        the tighter bounds; object keywords give a record that keeps the referenced
        record's fields, requirements and extra-key rules. ``nullable: true`` (3.0 style)
        still adds null; a ``type`` list admits null only if the reference does too.
        """
        self.check_keywords({k: v for k, v in schema.items() if k != "$ref"}, where)
        raw_type = schema.get("type")
        types = raw_type if isinstance(raw_type, list) else [raw_type] if raw_type else []
        concrete = {str(x) for x in types if x != "null"}
        admits_null = not types or "null" in types
        nullable = (isinstance(target, t.Nullable) and admits_null) or schema.get(
            "nullable"
        ) is True
        base = target.inner if isinstance(target, t.Nullable) else target
        if extra := siblings - _OBJECT_SIBLINGS - _SCALAR_SIBLINGS - {"nullable", "type"}:
            self.degrade(f"keywords {sorted(extra)} next to $ref", where)
        if siblings & _OBJECT_SIBLINGS:
            if concrete and "object" not in concrete:
                self.degrade(f"object keywords next to $ref with type {sorted(concrete)}", where)
            else:
                base = self.merged_record(base, schema, hint, where)
        elif concrete or siblings & _SCALAR_SIBLINGS:
            base = self.narrowed(base, schema, concrete, where)
        return t.Nullable(base) if nullable and not isinstance(base, t.Nullable) else base

    def alias_target(self, expr: t.TypeExpr, where: str) -> t.TypeExpr | None:
        """Follow named aliases to the type they stand for (defining components on demand).

        ``None`` when the chain passes a component that could not be translated, so the
        caller keeps the reference (and with it the component's diagnostics).
        """
        seen: set[str] = set()
        while isinstance(expr, t.Ref):
            if expr.name in seen:
                self.degrade(f"circular schema aliases through {expr.name!r}", where)
                return None
            seen.add(expr.name)
            if expr.name in self.degraded:
                return None
            definition = self.definitions.get(expr.name)
            if definition is None:
                raw = next((k for k, v in self.component_names.items() if v == expr.name), None)
                if raw is None or expr.name in self.pending:
                    return expr
                self.define(expr.name, self.doc["components"]["schemas"][raw], raw)
                definition = self.definitions[expr.name]
            if not isinstance(definition, t.Alias):
                return expr
            expr = definition.target
        return expr

    def narrowed(
        self, expr: t.TypeExpr, schema: dict[str, Any], concrete: set[str], where: str
    ) -> t.TypeExpr:
        """``expr`` (a scalar or list, maybe by name) with ``schema``'s refinements added."""
        resolved = self.alias_target(expr, where)
        if resolved is None:
            return expr
        inner_null = isinstance(resolved, t.Nullable)
        if isinstance(resolved, t.Nullable):
            resolved = resolved.inner
        keep_null = inner_null and (not concrete or "null" in (schema.get("type") or []))
        narrowed = self.narrowed_value(resolved, schema, concrete, where)
        if narrowed is None:
            return expr
        if narrowed is resolved and keep_null == inner_null:
            return expr  # nothing changed: keep the name
        return t.Nullable(narrowed) if keep_null else narrowed

    def narrowed_value(
        self, resolved: t.TypeExpr, schema: dict[str, Any], concrete: set[str], where: str
    ) -> t.TypeExpr | None:
        refines = set(schema) & _SCALAR_SIBLINGS
        if isinstance(resolved, t.Primitive):
            scalar = resolved.scalar
            if concrete:
                kind = _intersect_scalar(scalar, concrete)
                if kind is None:
                    self.degrade(f"type {sorted(concrete)} next to $ref to a {scalar.value}", where)
                    return None
                if kind is not scalar:
                    resolved = t.Primitive(kind, resolved.format, resolved.constraints)
                    scalar = kind
            if not refines:
                return resolved
            fmt = _format(resolved.format, schema.get("format"))
            if scalar in _STRING_SCALARS:
                scalar = _STRING_FORMATS.get(fmt, t.ScalarKind.STRING)
            constraints = self.tighter(resolved.constraints, _constraints(schema), where)
            return t.Primitive(scalar, fmt, constraints)
        if isinstance(resolved, t.ListOf) and not concrete - {"array"} and "format" not in schema:
            if not refines:
                return resolved
            constraints = self.tighter(resolved.constraints, _constraints(schema), where)
            return t.ListOf(resolved.item, constraints)
        if concrete and not refines and concrete == {"object"}:
            if self.resolve_record(resolved) is not None:
                return resolved
        self.degrade("type, format or bounds next to $ref to a schema they cannot narrow", where)
        return None

    def tighter(self, base: t.Constraints, extra: t.Constraints, where: str) -> t.Constraints:
        """Both sets of refinements hold: keep the tighter bound of each pair."""

        def pick(a: Any, b: Any, choose: Callable[[Any, Any], Any]) -> Any:
            return b if a is None else a if b is None else choose(a, b)

        pattern = base.pattern or extra.pattern
        if base.pattern and extra.pattern and base.pattern != extra.pattern:
            self.degrade("two different patterns apply next to $ref; only one is kept", where)
            pattern = base.pattern
        return t.Constraints(
            minimum=pick(base.minimum, extra.minimum, max),
            maximum=pick(base.maximum, extra.maximum, min),
            min_length=pick(base.min_length, extra.min_length, max),
            max_length=pick(base.max_length, extra.max_length, min),
            pattern=pattern,
            min_items=pick(base.min_items, extra.min_items, max),
            max_items=pick(base.max_items, extra.max_items, min),
        )

    def merged_record(
        self, base: t.TypeExpr, schema: dict[str, Any], hint: str, where: str
    ) -> t.TypeExpr:
        """The referenced record narrowed by object keywords written next to ``$ref``."""
        if self.alias_target(base, where) is None:
            return base
        record = self.resolve_record(base)
        if record is None or record.name == "_":
            self.degrade("object keywords next to $ref to a schema that is not a record", where)
            return base
        fields = {f.wire: f for f in record.fields}
        own = schema.get("properties") or {}
        name = self.unique_name(hint)
        for f in self.fields({"properties": own}, name, where):
            existing = fields.get(f.wire)
            if existing is None and record.closed:
                self.degrade(f"{f.wire!r} is not allowed by the referenced closed record", where)
            elif existing is None:
                fields[f.wire] = f
            elif existing.type != f.type:
                self.degrade(f"property {f.wire!r} is redeclared with another type", where)
        for wire in schema.get("required") or []:
            if wire not in fields:
                self.degrade(f"required {wire!r} names no property of the record", where)
            else:
                fields[wire] = dataclasses.replace(fields[wire], required=True)
        additional, closed = record.additional, record.closed
        extra_rule = schema.get("additionalProperties", True)
        if extra_rule is False:
            additional, closed = None, True
        elif isinstance(extra_rule, dict) and extra_rule and not closed:
            rule = self.expr(extra_rule, name + "Value", f"{where}.additionalProperties")
            if additional is not None and additional != rule:
                self.degrade("additionalProperties differs from the referenced record's", where)
            else:
                additional = rule
        taken: set[str] = set()
        merged = []
        for wire, f in fields.items():
            unique = self.distinct(f.name, taken, f"{where}.properties.{wire}")
            merged.append(
                f if unique == f.name else dataclasses.replace(f, name=unique, wire_name=wire)
            )
        return self.add(t.Record(name, tuple(merged), record.docs, additional, closed))

    def shape(
        self, schema: dict[str, Any], concrete: list[str], hint: str, where: str, *, named: bool
    ) -> t.TypeExpr:
        if "const" in schema:
            return t.Literal(schema["const"])
        if "allOf" in schema:
            return self.all_of(schema, hint, where, named=named)
        for key in ("oneOf", "anyOf"):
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
                return t.Primitive(t.ScalarKind.BOOLEAN)
            case None:
                return t.Primitive(t.ScalarKind.ANY)
        raise ContractError(f"{where}: unknown schema type {kind!r}")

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
        return self.add(t.Record(name, tuple(fields.values()), _docs(schema)))

    def resolve_record(self, expr: t.TypeExpr) -> t.Record | None:
        if isinstance(expr, t.Nullable):
            expr = expr.inner
        seen: set[str] = set()
        while isinstance(expr, t.Ref):
            if expr.name in seen:
                return None  # an alias cycle names no record
            seen.add(expr.name)
            definition = self.definitions.get(expr.name)
            if definition is None:
                raw = next((k for k, v in self.component_names.items() if v == expr.name), None)
                if raw is None or expr.name in self.pending:
                    return None
                self.define(expr.name, self.doc["components"]["schemas"][raw], raw)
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
        mapping = {v: k for k, v in (discriminator.get("mapping") or {}).items()}
        name = hint if named else self.unique_name(hint)
        self.pending.add(name)
        variants = []
        for index, member in enumerate(non_null):
            expr = self.structural(member, f"{name}Option{index + 1}", where, named=False)
            tag = None
            if discriminator and isinstance(member, dict) and "$ref" in member:
                tag = mapping.get(member["$ref"], member["$ref"].rsplit("/", 1)[-1])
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
_STRING_SCALARS = {t.ScalarKind.STRING, *_STRING_FORMATS.values()}
_SCALAR_SIBLINGS = {"format", "minimum", "maximum", "minLength", "maxLength", "pattern"}
_SCALAR_SIBLINGS |= {"minItems", "maxItems"}
_OBJECT_SIBLINGS = {"properties", "required", "additionalProperties"}


def _format(base: str | None, sibling: Any) -> str | None:
    """Both formats annotate the value; a secret marker is never given up."""
    if PASSWORD in (base, sibling):
        return PASSWORD
    return sibling if isinstance(sibling, str) else base


_JSON_TYPES = {
    t.ScalarKind.INTEGER: {"integer", "number"},
    t.ScalarKind.FLOAT: {"number"},
    t.ScalarKind.BOOLEAN: {"boolean"},
    **dict.fromkeys(_STRING_SCALARS, {"string"}),
}
_SCALAR_OF_TYPE = {
    "string": t.ScalarKind.STRING,
    "integer": t.ScalarKind.INTEGER,
    "number": t.ScalarKind.FLOAT,
    "boolean": t.ScalarKind.BOOLEAN,
}


def _intersect_scalar(scalar: t.ScalarKind, concrete: set[str]) -> t.ScalarKind | None:
    """The scalar a value of ``scalar`` that also has one of ``concrete`` types has."""
    if scalar is t.ScalarKind.ANY:
        kinds = {_SCALAR_OF_TYPE[c] for c in concrete if c in _SCALAR_OF_TYPE}
        return kinds.pop() if len(kinds) == 1 and len(concrete) == 1 else None
    if _JSON_TYPES.get(scalar, set()) & concrete:
        return scalar
    if scalar is t.ScalarKind.FLOAT and "integer" in concrete:
        return t.ScalarKind.INTEGER
    return None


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
