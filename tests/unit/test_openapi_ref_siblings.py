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
    # the reference admits no null, so ``type: [string, null]`` cannot add one
    assert got["maybe"] == t.Primitive(string, "x", t.Constraints(min_length=1, max_length=64))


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
            "cannot narrow",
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
    # the reference is kept (not any), so what it carries, such as a secret marker, survives
    assert fields_of_api(api) == {"k": t.Ref("Key")}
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


# ------------------------------------------------- Codex review of PR 119, one test each

SECRET = {"type": "string", "format": "password"}


def secret_param(sibling: dict[str, Any], schemas: dict[str, Any], **options: object):
    param = {"name": "key", "in": "path", "required": True, "schema": sibling}
    paths = {"/trips/{key}": {"get": {**get()["/x"]["get"], "parameters": [param]}}}
    api, diagnostics = translate(v31(paths, schemas), **options)
    (operation,) = api.operations
    return api, operation, diagnostics


def test_a_sibling_format_never_replaces_password() -> None:
    sibling = {"$ref": "#/components/schemas/Secret", "format": "uuid"}
    api, operation, _ = secret_param(sibling, {"Secret": SECRET})
    assert operation.params[0].type == t.Primitive(t.ScalarKind.STRING, "password")
    assert operation_has_secret(api, operation)


def test_lenient_unsupported_siblings_keep_the_secret_reference() -> None:
    sibling = {"$ref": "#/components/schemas/Secret", "enum": ["a"], "minLength": 2}
    api, operation, diagnostics = secret_param(sibling, {"Secret": SECRET}, strict=False)
    assert operation_has_secret(api, operation)
    assert any(d.code == "openapi.degraded" for d in diagnostics)


def test_alias_cycles_are_reported_not_followed_forever() -> None:
    schemas = {
        "A": {"$ref": "#/components/schemas/B"},
        "B": {"$ref": "#/components/schemas/A"},
        "Holder": holder(k={"$ref": "#/components/schemas/A", "minLength": 1}),
    }
    result = openapi(v31(get(), schemas))
    assert result.diagnostics.has_errors
    api, diagnostics = translate(v31(get(), schemas), strict=False)
    assert fields_of_api(api) == {"k": t.Ref("A")}
    assert any("circular" in str(d) for d in diagnostics)


def test_sibling_types_intersect_with_the_reference() -> None:
    schemas = {
        "Num": {"type": "number"},
        "Free": {},
        "Holder": holder(
            whole={"$ref": "#/components/schemas/Num", "type": "integer"},
            same={"$ref": "#/components/schemas/Num", "type": "number"},
            text={"$ref": "#/components/schemas/Free", "type": "string", "format": "password"},
        ),
    }
    got = fields_of(v31(get(), schemas))
    assert got["whole"] == t.Primitive(t.ScalarKind.INTEGER)
    assert got["same"] == t.Ref("Num")  # nothing narrowed: the name is kept
    assert got["text"] == t.Primitive(t.ScalarKind.STRING, "password")
    clash = {
        "Num": {"type": "number"},
        "Holder": holder(k={"$ref": "#/components/schemas/Num", "type": "string"}),
    }
    assert openapi(v31(get(), clash)).diagnostics.has_errors


def test_object_refinements_keep_extra_key_rules() -> None:
    closed = {
        "type": "object",
        "properties": {"id": {"type": "string"}},
        "additionalProperties": False,
    }
    typed = {
        "type": "object",
        "properties": {"id": {"type": "string"}},
        "additionalProperties": {"type": "integer"},
    }
    schemas = {
        "Closed": closed,
        "Typed": typed,
        "Open": {"type": "object", "properties": {"id": {"type": "string"}}},
        "Holder": holder(
            closed={"$ref": "#/components/schemas/Closed", "required": ["id"]},
            typed={"$ref": "#/components/schemas/Typed", "required": ["id"]},
            shut={"$ref": "#/components/schemas/Open", "additionalProperties": False},
            ints={"$ref": "#/components/schemas/Open", "additionalProperties": {"type": "integer"}},
        ),
    }
    api, _ = translate(v31(get(), schemas))
    records = {}
    for name, expr in fields_of_api(api).items():
        assert isinstance(expr, t.Ref)
        record = api.type(expr.name)
        assert isinstance(record, t.Record)
        records[name] = (record.closed, record.additional)
    integer = t.Primitive(t.ScalarKind.INTEGER)
    assert records == {
        "closed": (True, None),
        "typed": (False, integer),
        "shut": (True, None),
        "ints": (False, integer),
    }


def test_redeclared_properties_keep_requiredness_and_report_conflicts() -> None:
    base = {"type": "object", "required": ["id"], "properties": {"id": {"type": "string"}}}
    same = {"$ref": "#/components/schemas/Base", "properties": {"id": {"type": "string"}}}
    api, _ = translate(v31(get(), {"Base": base, "Holder": holder(k=same)}))
    (expr,) = fields_of_api(api).values()
    assert isinstance(expr, t.Ref)
    record = api.type(expr.name)
    assert isinstance(record, t.Record)
    assert [(f.wire, f.required) for f in record.fields] == [("id", True)]
    other = {"$ref": "#/components/schemas/Base", "properties": {"id": {"type": "integer"}}}
    result = openapi(v31(get(), {"Base": base, "Holder": holder(k=other)}))
    assert any("redeclared" in str(d) for d in result.diagnostics)


@pytest.mark.parametrize(
    ("schemas", "message"),
    [
        (
            {
                "Closed": {
                    "type": "object",
                    "properties": {"a": {"type": "string"}},
                    "additionalProperties": False,
                },
                "Holder": holder(
                    k={"$ref": "#/components/schemas/Closed", "properties": {"b": {}}}
                ),
            },
            "closed record",
        ),
        (
            {
                "Base": {"type": "object", "properties": {"a": {"type": "string"}}},
                "Holder": holder(k={"$ref": "#/components/schemas/Base", "required": ["zz"]}),
            },
            "names no property",
        ),
        (
            {
                "Typed": {
                    "type": "object",
                    "properties": {"a": {"type": "string"}},
                    "additionalProperties": {"type": "string"},
                },
                "Holder": holder(
                    k={
                        "$ref": "#/components/schemas/Typed",
                        "additionalProperties": {"type": "integer"},
                    }
                ),
            },
            "additionalProperties differs",
        ),
        (
            {
                "Key": KEY,
                "Holder": holder(k={"$ref": "#/components/schemas/Key", "required": ["a"]}),
            },
            "not a record",
        ),
        (
            {
                "Base": {"type": "object", "properties": {"a": {"type": "string"}}},
                "Holder": holder(
                    k={"$ref": "#/components/schemas/Base", "type": "string", "required": ["a"]}
                ),
            },
            "object keywords next to $ref with type",
        ),
    ],
)
def test_object_refinements_the_model_cannot_hold(schemas: dict[str, Any], message: str) -> None:
    result = openapi(v31(get(), schemas))
    assert any(message in str(d) for d in result.diagnostics), [str(d) for d in result.diagnostics]


def test_vendor_extensions_next_to_a_ref_are_ignored() -> None:
    k = {"$ref": "#/components/schemas/Key", "x-internal": True}
    assert fields_of(v31(get(), {"Key": KEY, "Holder": holder(k=k)})) == {"k": t.Ref("Key")}


def test_nullable_scalars_can_be_refined() -> None:
    sibling = {"$ref": "#/components/schemas/Maybe", "format": "password"}
    api, operation, _ = secret_param(sibling, {"Maybe": {"type": ["string", "null"]}})
    assert operation.params[0].type == t.Nullable(t.Primitive(t.ScalarKind.STRING, "password"))
    assert operation_has_secret(api, operation)
    # a nullable alias reached through a plain pointer keeps null only if the sibling allows it
    schemas = {
        "Wrap": holder(v={"type": ["string", "null"]}),
        "Holder": holder(
            kept={"$ref": "#/components/schemas/Wrap/properties/v", "maxLength": 3},
            dropped={
                "$ref": "#/components/schemas/Wrap/properties/v",
                "type": "string",
                "maxLength": 3,
            },
        ),
    }
    got = fields_of(v31(get(), schemas))
    short = t.Primitive(t.ScalarKind.STRING, None, t.Constraints(max_length=3))
    assert got == {"kept": t.Nullable(short), "dropped": short}


def test_selected_operations_still_report_their_broken_components() -> None:
    schemas = {"Broken": {"type": "object", "not": {}}}
    param = {
        "name": "q",
        "in": "query",
        "schema": {"$ref": "#/components/schemas/Broken", "minLength": 1},
    }
    paths = {"/x": {"get": {**get()["/x"]["get"], "parameters": [param]}}}
    result = openapi(v31(paths, schemas), select=["op"])
    assert result.diagnostics.has_errors
    assert not any(d.code == "model.outside-selection" for d in result.diagnostics)


def test_lenient_mode_keeps_one_of_two_patterns() -> None:
    schemas = {
        "Key": {"type": "string", "pattern": "^a"},
        "Holder": holder(k={"$ref": "#/components/schemas/Key", "pattern": "z$"}),
    }
    api, diagnostics = translate(v31(get(), schemas), strict=False)
    assert fields_of_api(api) == {
        "k": t.Primitive(t.ScalarKind.STRING, None, t.Constraints(pattern="^a"))
    }
    assert any("patterns" in str(d) for d in diagnostics)


def test_percent_encoded_slashes_are_pointer_separators() -> None:
    schemas = {
        "Wrap": holder(id={"type": "boolean"}),
        "Holder": holder(k={"$ref": "#/components/schemas/Wrap%2Fproperties%2Fid"}),
    }
    assert fields_of(v31(get(), schemas)) == {"k": t.Primitive(t.ScalarKind.BOOLEAN)}


def test_remaining_reference_shapes() -> None:
    schemas = {
        # Holder comes first, so the components it refines are defined on demand
        "Holder": holder(
            early={"$ref": "#/components/schemas/Late", "maxLength": 2},
            tags={"$ref": "#/components/schemas/Tags", "type": "array"},
            obj={"$ref": "#/components/schemas/Base", "type": "object"},
        ),
        "Late": {"type": "string"},
        "Tags": {"type": "array", "items": {"type": "string"}},
        "Base": {"type": "object", "properties": {"a": {"type": "string"}}},
    }
    got = fields_of(v31(get(), schemas))
    assert got == {
        "early": t.Primitive(t.ScalarKind.STRING, None, t.Constraints(max_length=2)),
        "tags": t.Ref("Tags"),
        "obj": t.Ref("Base"),
    }


@pytest.mark.parametrize(
    "sibling",
    [
        {"$ref": "#/components/schemas/Num", "type": "string"},  # no common type
        {"$ref": "#/components/schemas/Color", "format": "password"},  # an enum
        {"$ref": "#/components/schemas/Broken", "required": ["a"]},  # degraded component
        {"$ref": "#/components/schemas/Bag", "required": ["a"]},  # a map, not a record
        {"$ref": "#/components/schemas/Num", "type": "object"},  # a number is no object
        {"$ref": "#/components/schemas/Holder", "maxLength": 1},  # still being defined
    ],
)
def test_lenient_refinements_that_cannot_apply_keep_the_reference(sibling: dict[str, Any]) -> None:
    schemas = {
        "Num": {"type": "number"},
        "Color": {"type": "string", "enum": ["red", "blue"]},
        "Broken": {"type": "object", "not": {}},
        "Bag": {"type": "object", "additionalProperties": {"type": "string"}},
        "Holder": holder(k=sibling),
    }
    api, _ = translate(v31(get(), schemas), strict=False)
    target = sibling["$ref"].rsplit("/", 1)[-1]
    assert fields_of_api(api) == {"k": t.Ref(target)}


def test_all_of_over_an_alias_cycle_is_unsupported() -> None:
    schemas = {
        "A": {"$ref": "#/components/schemas/B"},
        "B": {"$ref": "#/components/schemas/A"},
        "C": {"allOf": [{"$ref": "#/components/schemas/A"}, {"type": "object"}]},
    }
    assert openapi(v31(get(), schemas)).diagnostics.has_errors
