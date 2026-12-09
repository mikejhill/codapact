"""OpenAPI 3.1 keywords next to ``$ref`` apply (JSON Schema 2020-12); 3.0 ignores them."""

from __future__ import annotations

from typing import Any

import pytest

from codapact.model import types as t
from codapact.runtime.redact import operation_has_secret
from tests.unit.test_sources import get, openapi, spec

KEY = {"type": "string", "minLength": 1, "maxLength": 64}


def v31(paths: dict[str, Any], schemas: dict[str, Any]) -> dict[str, Any]:
    return {**spec(paths, schemas), "openapi": "3.1.0"}


def holder(**fields: Any) -> dict[str, Any]:
    return {"type": "object", "properties": fields}


def translate(doc: dict[str, Any], **options: object):
    result = openapi(doc, **options)
    assert result.api is not None, [str(d) for d in result.diagnostics]
    return result.api, result.diagnostics


def fields_of(doc: dict[str, Any]) -> dict[str, t.TypeExpr]:
    api, _ = translate(doc)
    record = api.type("Holder")
    assert isinstance(record, t.Record)
    return {f.name: f.type for f in record.fields}


def test_format_next_to_a_ref_marks_the_value_secret_in_3_1() -> None:
    key = {"$ref": "#/components/schemas/Key", "format": "password"}
    param = {"name": "key", "in": "path", "required": True, "schema": key}
    paths = {"/trips/{key}": {"get": {**get()["/x"]["get"], "parameters": [param]}}}
    api, _ = translate(v31(paths, {"Key": KEY}))
    (operation,) = api.operations
    assert operation.params[0].type == t.Primitive(
        t.ScalarKind.STRING, "password", t.Constraints(min_length=1, max_length=64)
    )
    assert operation_has_secret(api, operation)


def test_3_0_ignores_keywords_next_to_a_ref_and_says_so() -> None:
    schemas = {
        "Key": KEY,
        "Holder": holder(k={"$ref": "#/components/schemas/Key", "format": "password"}),
    }
    api, diagnostics = translate(spec(get(), schemas))
    record = api.type("Holder")
    assert isinstance(record, t.Record)
    assert record.fields[0].type == t.Ref("Key")
    assert any(d.code == "openapi.ref-siblings-ignored" for d in diagnostics)


def test_3_0_still_honours_nullable_next_to_a_ref_with_other_keywords() -> None:
    k = {"$ref": "#/components/schemas/Key", "nullable": True, "format": "password"}
    api, _ = translate(spec(get(), {"Key": KEY, "Holder": holder(k=k)}))
    record = api.type("Holder")
    assert isinstance(record, t.Record)
    assert record.fields[0].type == t.Nullable(t.Ref("Key"))


def test_annotations_next_to_a_ref_keep_the_named_type() -> None:
    k = {"$ref": "#/components/schemas/Key", "description": "the edit key", "deprecated": True}
    assert fields_of(v31(get(), {"Key": KEY, "Holder": holder(k=k)})) == {"k": t.Ref("Key")}


def test_refinements_keep_the_tighter_bound_and_follow_aliases() -> None:
    schemas = {
        "Key": KEY,
        "Alias": {"$ref": "#/components/schemas/Key"},
        "Count": {"type": "integer", "minimum": 0, "maximum": 10},
        "Tags": {"type": "array", "items": {"type": "string"}, "maxItems": 5},
        "Holder": holder(
            short={"$ref": "#/components/schemas/Alias", "maxLength": 8, "minLength": 0},
            loose={"$ref": "#/components/schemas/Key", "maxLength": 100, "pattern": "^[a-z]+$"},
            when={"$ref": "#/components/schemas/Key", "format": "date"},
            count={"$ref": "#/components/schemas/Count", "minimum": 2, "maximum": 50},
            tags={"$ref": "#/components/schemas/Tags", "minItems": 1, "maxItems": 9},
            maybe={"$ref": "#/components/schemas/Key", "type": ["string", "null"], "format": "x"},
        ),
    }
    got = fields_of(v31(get(), schemas))
    string = t.ScalarKind.STRING
    assert got["short"] == t.Primitive(string, None, t.Constraints(min_length=1, max_length=8))
    assert got["loose"] == t.Primitive(
        string, None, t.Constraints(min_length=1, max_length=64, pattern="^[a-z]+$")
    )
    assert got["when"] == t.Primitive(
        t.ScalarKind.DATE, "date", t.Constraints(min_length=1, max_length=64)
    )
    assert got["count"] == t.Primitive(
        t.ScalarKind.INTEGER, None, t.Constraints(minimum=2, maximum=10)
    )
    assert got["tags"] == t.ListOf(t.Primitive(string), t.Constraints(min_items=1, max_items=5))
    assert got["maybe"] == t.Nullable(
        t.Primitive(string, "x", t.Constraints(min_length=1, max_length=64))
    )


def test_object_keywords_next_to_a_ref_merge_like_all_of() -> None:
    schemas = {
        "Base": {"type": "object", "properties": {"id": {"type": "string"}}},
        "Holder": holder(
            more={
                "$ref": "#/components/schemas/Base",
                "properties": {"extra": {"type": "integer"}},
                "required": ["id"],
                "nullable": True,
            }
        ),
    }
    api, _ = translate(v31(get(), schemas))
    record = api.type("Holder")
    assert isinstance(record, t.Record)
    more = record.fields[0].type
    assert isinstance(more, t.Nullable) and isinstance(more.inner, t.Ref)
    merged = api.type(more.inner.name)
    assert isinstance(merged, t.Record)
    assert {f.wire: f.required for f in merged.fields} == {"id": True, "extra": False}


@pytest.mark.parametrize(
    ("schemas", "message"),
    [
        (
            {"Key": KEY, "Holder": holder(k={"$ref": "#/components/schemas/Key", "enum": ["a"]})},
            "next to $ref",
        ),
        (
            {
                "Base": {"type": "object", "properties": {"id": {"type": "string"}}},
                "Holder": holder(k={"$ref": "#/components/schemas/Base", "format": "password"}),
            },
            "non-scalar",
        ),
        (
            {
                "Key": {"type": ["string", "null"]},
                "Holder": holder(k={"$ref": "#/components/schemas/Key", "format": "password"}),
            },
            "nullable scalar",
        ),
        (
            {
                "Key": {"type": "string", "pattern": "^a"},
                "Holder": holder(k={"$ref": "#/components/schemas/Key", "pattern": "^b"}),
            },
            "two different patterns",
        ),
        (
            {"Key": KEY, "Holder": holder(k={"$ref": "#/components/schemas/Key", "bogus": 1})},
            "bogus",
        ),
    ],
)
def test_siblings_the_model_cannot_hold_are_reported(schemas: dict[str, Any], message: str) -> None:
    result = openapi(v31(get(), schemas))
    assert result.diagnostics.has_errors
    assert any(message in str(d) for d in result.diagnostics), [str(d) for d in result.diagnostics]


def test_percent_encoded_references_resolve() -> None:
    schemas = {
        "Trip Key": KEY,
        "Wrap": holder(**{"a b": {"type": "boolean"}}),
        "Holder": holder(
            a={"$ref": "#/components/schemas/Trip%20Key"},
            b={"$ref": "#/components/schemas/Wrap/properties/a%20b"},
        ),
    }
    got = fields_of(v31(get(), schemas))
    assert isinstance(got["a"], t.Ref)
    assert got["b"] == t.Primitive(t.ScalarKind.BOOLEAN)


def test_lenient_mode_degrades_unholdable_siblings_to_any() -> None:
    schemas = {"Key": KEY, "Holder": holder(k={"$ref": "#/components/schemas/Key", "enum": ["a"]})}
    api, diagnostics = translate(v31(get(), schemas), strict=False)
    assert fields_of_api(api) == {"k": t.Primitive(t.ScalarKind.ANY)}
    assert any(d.code == "openapi.degraded" for d in diagnostics)


def fields_of_api(api: Any) -> dict[str, t.TypeExpr]:
    record = api.type("Holder")
    assert isinstance(record, t.Record)
    return {f.name: f.type for f in record.fields}


def test_object_keywords_alone_each_merge() -> None:
    base = {"type": "object", "properties": {"id": {"type": "string"}}}
    ref = {"$ref": "#/components/schemas/Base"}
    schemas = {
        "Base": base,
        "Holder": holder(
            needs={**ref, "required": ["id"]},
            adds={**ref, "properties": {"n": {"type": "integer"}}},
        ),
    }
    api, _ = translate(v31(get(), schemas))
    shapes = {}
    for name, expr in fields_of_api(api).items():
        assert isinstance(expr, t.Ref)
        record = api.type(expr.name)
        assert isinstance(record, t.Record)
        shapes[name] = {f.wire: f.required for f in record.fields}
    assert shapes == {"needs": {"id": True}, "adds": {"id": False, "n": False}}
