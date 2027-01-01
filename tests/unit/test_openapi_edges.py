"""OpenAPI translation edge cases not covered by the main source tests."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from codapact.model import types as t
from codapact.model.api import HttpBinding, ParamLocation
from codapact.model.rewrite import returns_bytes
from tests.unit.test_sources import get, openapi, spec


def ok(doc: dict[str, Any], **options: object):
    result = openapi(doc, **options)
    assert result.api is not None, [str(d) for d in result.diagnostics]
    return result.api, result.diagnostics


def test_schema_shapes() -> None:
    schemas = {
        "Multi": {"type": ["string", "integer"]},
        "Codes": {"enum": [1, "two", "2x", "-", None]},
        "Bag": {"type": "object", "additionalProperties": {"type": "integer"}},
        "AnyMap": {"type": "object"},
        "Closed": {
            "type": "object",
            "properties": {"a": {"type": "string"}},
            "additionalProperties": False,
        },
        "Single": {"oneOf": [{"$ref": "#/components/schemas/Closed"}, {"type": "null"}]},
        "Ptr": {"$ref": "#/components/schemas/Closed/properties/a"},
        "MaybeClosed": {"$ref": "#/components/schemas/Closed", "nullable": True},
        "Day": {"type": "string", "format": "date", "pattern": "^\\d"},
        "Blob": {"type": "string", "format": "binary"},
        "Num": {"type": "number", "minimum": 0, "maximum": 1},
        "Flag": {"type": "boolean"},
        "Arr": {"items": {"type": "integer"}, "minItems": 1},
        "Mixed": {"allOf": [{"$ref": "#/components/schemas/Bag"}], "description": "x"},
        "Merged": {
            "allOf": [{"$ref": "#/components/schemas/Closed"}],
            "properties": {"b": {"type": "integer"}},
        },
        "Nested": {"allOf": [{"$ref": "#/components/schemas/Alias"}]},
        "Alias": {"$ref": "#/components/schemas/Closed"},
        "1st": {"type": "string"},
    }
    api, _ = ok(spec(get(), schemas))
    names = {d.name for d in api.types}
    assert {"Multi", "Codes", "Bag", "Closed", "T1St"} <= names
    assert isinstance(api.type("Multi"), t.Union)
    codes = api.type("Codes")
    assert isinstance(codes, t.Enum)
    assert [v.name for v in codes.values] == ["v1", "two", "v2_x", "value"]
    bag = api.type("Bag")
    assert bag == t.Alias("Bag", t.MapOf(t.Primitive(t.ScalarKind.INTEGER)))
    closed = api.type("Closed")
    assert isinstance(closed, t.Record) and closed.closed
    assert api.type("Single") == t.Alias("Single", t.Nullable(t.Ref("Closed")))
    merged = api.type("Merged")
    assert isinstance(merged, t.Record) and [f.name for f in merged.fields] == ["a", "b"]


def test_parameters_and_responses() -> None:
    paths = {
        "/items/{id}": {
            "parameters": [{"$ref": "#/components/parameters/Id"}],
            "post": {
                "operationId": "make",
                "callbacks": {"x": {}},
                "parameters": [
                    {"name": "id", "in": "query", "schema": {"type": "string"}},
                    {"name": "X-Req", "in": "header", "schema": {"type": "string"}},
                    {"name": "s", "in": "cookie", "schema": {"type": "string"}},
                ],
                "requestBody": {"content": {"application/json": {"schema": {"type": "object"}}}},
                "responses": {
                    "200": {"content": {"text/csv": {}}},
                    "201": {"content": {"application/json": {"schema": {"type": "integer"}}}},
                    "4XX": {"content": {"application/json": {"schema": {"type": "string"}}}},
                    "5XX": {"description": "x"},
                    "default": {"$ref": "#/components/responses/Err"},
                    "599": {"description": "x"},
                },
            },
        }
    }
    doc = spec(paths)
    doc["components"]["parameters"] = {
        "Id": {"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}
    }
    doc["components"]["responses"] = {
        "Err": {"content": {"application/octet-stream": {}}, "description": "bad"}
    }
    api, diagnostics = ok(doc)
    operation = api.operation("make")
    names = [p.name for p in operation.params]
    assert names[:2] == ["id", "query_id"]
    assert {e.name for e in operation.errors} == {
        "client_error",
        "server_error",
        "default_error",
        "status_599",
    }
    assert any(d.code == "openapi.multiple-results" for d in diagnostics)
    assert any(d.code == "openapi.ignored" for d in diagnostics)
    binding = operation.bindings[0]
    assert {p.location for p in binding.params} >= {ParamLocation.HEADER, ParamLocation.COOKIE}


@pytest.mark.parametrize(
    ("paths", "message"),
    [
        (get(parameters=[{"name": "q", "in": "body"}]), "invalid parameter"),
        ({"/x": []}, "must be an object"),
        ({"/x": {"get": []}}, "must be an object"),
        ({"/x": {"get": {"operationId": "a", "responses": []}}}, "responses must be an object"),
        (
            get(responses={"200": {"content": {"application/json": {"schema": {"type": "x"}}}}}),
            "unknown schema type",
        ),
        (
            get(responses={"200": {"content": {"application/json": {"schema": 3}}}}),
            "schema must be an object",
        ),
        (
            get(responses={"200": {"$ref": "#/components/responses/A"}}),
            "unresolved",
        ),
        (
            {
                "/x": {"get": {"operationId": "a", "responses": {"204": {}}}},
                "/y": {"get": {"operationId": "a", "responses": {"204": {}}}},
            },
            "duplicate operation",
        ),
    ],
)
def test_invalid_operations(paths: dict[str, Any], message: str) -> None:
    result = openapi(spec(paths))
    assert result.api is None
    assert message in " ".join(str(d) for d in result.diagnostics)


def test_circular_reference() -> None:
    doc = spec(get(responses={"200": {"$ref": "#/components/responses/A"}}))
    doc["components"]["responses"] = {"A": {"$ref": "#/components/responses/A"}}
    assert openapi(doc).api is None


@pytest.mark.parametrize(
    "parameter",
    [
        {"name": "q", "in": "query", "content": {"application/json": {}}},
        {"name": "q", "in": "header", "style": "deepObject", "schema": {"type": "object"}},
        {"name": "q", "in": "query", "schema": {"$ref": "other.yaml#/x"}},
    ],
)
def test_unsupported_parameters(parameter: dict[str, Any]) -> None:
    assert openapi(spec(get(parameters=[parameter]))).diagnostics.has_errors
    _, diagnostics = ok(spec(get(parameters=[parameter])), strict=False)
    assert any(d.code == "openapi.degraded" for d in diagnostics)


def test_lenient_unsupported_schemas_become_any() -> None:
    schemas = {
        "Weird": {"type": "object", "not": {}},
        "BadEnum": {"enum": [{"a": 1}]},
        "BadAll": {"allOf": [{"type": "string"}, {"type": "integer"}]},
    }
    api, _ = ok(spec(get(), schemas), strict=False)
    for name in schemas:
        assert api.type(name) == t.Alias(name, t.Primitive(t.ScalarKind.ANY))


def test_unsupported_response_media() -> None:
    doc = spec(get(responses={"200": {"content": {"xml": {}}}}))
    api, _ = ok(doc, strict=False)
    assert api.operations == ()


@pytest.mark.parametrize(
    "media", ["image/png", "image/*", "application/pdf", "application/xml; charset=utf-8"]
)
def test_any_other_media_type_is_a_file(media: str) -> None:
    content = {"content": {media: {"schema": {"type": "string"}}}}
    api, _ = ok(spec(get(responses={"200": content, "404": content})))
    operation = api.operations[0]
    assert operation.result == t.Primitive(t.ScalarKind.BYTES, "binary")
    binding = operation.binding(HttpBinding)
    assert binding is not None
    assert [(r.status, r.media_type) for r in binding.responses] == [("200", media), ("404", None)]
    assert operation.errors[0].type is None


@pytest.mark.parametrize(
    ("media", "scalar"),
    [
        ("application/json ; charset=utf-8", t.ScalarKind.STRING),
        ("Text/Plain", t.ScalarKind.STRING),
        ("Application/Octet-Stream", t.ScalarKind.BYTES),
    ],
)
def test_media_types_ignore_case_and_spaces(media: str, scalar: t.ScalarKind) -> None:
    content = {"content": {media: {"schema": {"type": "string"}}}}
    api, _ = ok(spec(get(responses={"200": content})))
    result = api.operations[0].result
    assert isinstance(result, t.Primitive) and result.scalar is scalar


def test_a_binary_string_inside_json_is_not_a_file() -> None:
    binary = {"schema": {"type": "string", "format": "binary"}}
    for media, file in (("application/json", False), ("image/png", True)):
        api, _ = ok(spec(get(responses={"200": {"content": {media: binary}}})))
        assert returns_bytes(api, api.operations[0]) is file
        custom = dataclasses.replace(api.operations[0], bindings=())
        assert returns_bytes(api, custom)


def test_declared_json_and_text_win_over_a_file() -> None:
    for other in ("application/json", "text/plain"):
        content = {"application/pdf": {}, other: {"schema": {"type": "string"}}}
        api, _ = ok(spec(get(responses={"200": {"content": content}})))
        assert api.operations[0].result == t.Primitive(t.ScalarKind.STRING)


def test_nullable_components_are_nullable_at_every_reference() -> None:
    schemas = {
        "Flag": {"type": ["string", "null"], "enum": ["red", "", None]},
        "Fmt": {
            "type": ["object", "null"],
            "required": ["format"],
            "properties": {"format": {"type": "string"}},
        },
        "Legacy": {"type": "string", "nullable": True},
        "Holder": {
            "type": "object",
            "properties": {
                "flag": {"$ref": "#/components/schemas/Flag"},
                "fmt": {"$ref": "#/components/schemas/Fmt"},
                "legacy": {"$ref": "#/components/schemas/Legacy", "nullable": True},
            },
        },
    }
    api, _ = ok(spec(get(), schemas))
    holder = api.type("Holder")
    assert isinstance(holder, t.Record)
    types = {f.name: f.type for f in holder.fields}
    assert types == {
        "flag": t.Nullable(t.Ref("Flag")),
        "fmt": t.Nullable(t.Ref("Fmt")),
        "legacy": t.Nullable(t.Ref("Legacy")),
    }
    assert isinstance(api.type("Flag"), t.Enum)
    assert isinstance(api.type("Fmt"), t.Record)


def test_all_of_nullable_wrapper_and_required_overlay() -> None:
    schemas = {
        "Base": {
            "type": "object",
            "properties": {"name": {"type": ["string", "null"]}, "group": {"type": "string"}},
        },
        "New": {"allOf": [{"$ref": "#/components/schemas/Base"}, {"required": ["name", "group"]}]},
        "Typed": {
            "allOf": [{"$ref": "#/components/schemas/Base"}],
            "type": "object",
            "required": ["group"],
        },
        "Wrapper": {
            "type": "object",
            "properties": {
                "maybe": {"allOf": [{"$ref": "#/components/schemas/Base"}], "nullable": True}
            },
        },
    }
    api, diagnostics = ok(spec(get(), schemas))
    assert not diagnostics.has_errors
    new = api.type("New")
    assert isinstance(new, t.Record)
    assert {f.name: f.required for f in new.fields} == {"name": True, "group": True}
    typed = api.type("Typed")
    assert isinstance(typed, t.Record)
    assert {f.name: f.required for f in typed.fields} == {"name": False, "group": True}
    wrapper = api.type("Wrapper")
    assert isinstance(wrapper, t.Record)
    assert wrapper.fields[0].type == t.Nullable(t.Ref("Base"))


def test_all_of_required_overlay_must_name_declared_fields() -> None:
    schemas = {
        "Base": {"type": "object", "properties": {"a": {"type": "string"}}},
        "Bad": {"allOf": [{"$ref": "#/components/schemas/Base"}, {"required": ["zz"]}]},
    }
    result = openapi(spec(get(), schemas))
    assert any("'zz'" in str(d) for d in result.diagnostics)


def test_signed_and_colliding_property_names() -> None:
    schemas = {
        "Reactions": {
            "type": "object",
            "properties": {
                "+1": {"type": "integer"},
                "-1": {"type": "integer"},
                "1": {"type": "integer"},
                "a-b": {"type": "string"},
                "a_b": {"type": "string"},
            },
        }
    }
    api, _ = ok(spec(get(), schemas))
    record = api.type("Reactions")
    assert isinstance(record, t.Record)
    assert [(f.name, f.wire) for f in record.fields] == [
        ("plus_1", "+1"),
        ("minus_1", "-1"),
        ("n1", "1"),
        ("a_b", "a-b"),
        ("a_b_2", "a_b"),
    ]


def test_inline_all_of_members_keep_keyword_checks() -> None:
    inline = {"type": "object", "properties": {"x": {"type": "string"}}, "not": {}}
    schemas = {
        "Base": {"type": "object", "properties": {"a": {"type": "string"}}},
        "Odd": {"allOf": [{"$ref": "#/components/schemas/Base"}, inline]},
    }
    result = openapi(spec(get(), schemas))
    assert any("not" in d.message for d in result.diagnostics if d.severity.value == "error")
    api, _ = ok(spec(get(), schemas), strict=False)
    assert api.type("Odd") == t.Alias("Odd", t.Primitive(t.ScalarKind.ANY))


def test_colliding_property_names_are_suffixed_and_keep_wire_names() -> None:
    # Found by the property tests (fooBar vs foo_bar); every collision is reported.
    schemas = {
        "Rollup": {
            "type": "object",
            "properties": {
                "+1": {"type": "integer"},
                "-1": {"type": "integer"},
                "fooBar": {"type": "string"},
                "foo_bar": {"type": "string"},
            },
        },
        "Merged": {
            "allOf": [
                {"$ref": "#/components/schemas/Rollup"},
                {"type": "object", "properties": {"foo-bar": {"type": "boolean"}}},
            ]
        },
    }
    api, diagnostics = ok(spec(get(), schemas))
    rollup = api.type("Rollup")
    assert isinstance(rollup, t.Record)
    assert [(f.name, f.wire) for f in rollup.fields] == [
        ("plus_1", "+1"),
        ("minus_1", "-1"),
        ("foo_bar", "fooBar"),
        ("foo_bar_2", "foo_bar"),
    ]
    merged = api.type("Merged")
    assert isinstance(merged, t.Record)
    assert [f.wire for f in merged.fields] == ["+1", "-1", "fooBar", "foo_bar", "foo-bar"]
    assert len({f.name for f in merged.fields}) == 5
    assert sum(d.code == "openapi.name-collision" for d in diagnostics) == 2


def test_colliding_parameter_names_are_suffixed() -> None:
    parameters = [
        {"name": "fooBar", "in": "query", "schema": {"type": "string"}},
        {"name": "foo_bar", "in": "query", "schema": {"type": "string"}},
        {"name": "body", "in": "query", "schema": {"type": "string"}},
        {"name": "request_body", "in": "header", "schema": {"type": "string"}},
    ]
    doc = spec(
        get(
            parameters=parameters,
            requestBody={"content": {"application/json": {"schema": {"type": "string"}}}},
        )
    )
    api, _ = ok(doc)
    names = [p.name for p in api.operations[0].params]
    assert names == ["foo_bar", "query_foo_bar", "body", "request_body", "request_body_2"]


def test_defaults_outside_the_enum_are_dropped() -> None:
    enum = {"type": "string", "enum": ["my", "team"]}
    parameters = [
        {"name": "bad", "in": "query", "schema": {**enum, "default": "my, team"}},
        {"name": "good", "in": "query", "schema": {**enum, "default": "team"}},
        {"name": "free", "in": "query", "schema": {"type": "integer", "default": 5}},
    ]
    api, _ = ok(spec(get(parameters=parameters)))
    defaults = {p.name: p.default for p in api.operations[0].params}
    assert defaults == {"bad": None, "good": "team", "free": 5}
