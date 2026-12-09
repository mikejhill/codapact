"""OpenAPI 3.1 keywords next to ``$ref`` (JSON Schema 2020-12); 3.0 ignores them.

codapact narrows a reference to a plain scalar by its siblings' ``type``, ``format`` and
bounds. Every other sibling is reported as a warning and the reference is kept as it is.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from codapact.core.diagnostics import Diagnostics
from codapact.model import types as t
from codapact.runtime.redact import operation_has_secret, redact
from codapact.sources.base import SourceInput
from codapact.sources.loader import SourceDocument
from codapact.sources.openapi import OpenApiSource
from codapact.sources.openapi.translator import _Translator
from tests.unit.test_sources import get, openapi, spec

KEY = {"type": "string", "minLength": 1, "maxLength": 64}
SECRET = {"type": "string", "format": "password"}
STRING = t.ScalarKind.STRING
IGNORED = "openapi.ref-siblings-ignored"


def v31(paths: dict[str, Any], schemas: dict[str, Any]) -> dict[str, Any]:
    return {**spec(paths, schemas), "openapi": "3.1.0"}


def holder(**fields: Any) -> dict[str, Any]:
    return {"type": "object", "properties": fields}


def translate(doc: dict[str, Any], **options: object):
    result = openapi(doc, **options)
    assert result.api is not None, [str(d) for d in result.diagnostics]
    assert not result.diagnostics.has_errors, [str(d) for d in result.diagnostics]
    return result.api, result.diagnostics


def fields_of(doc: dict[str, Any], **options: object) -> dict[str, t.TypeExpr]:
    api, _ = translate(doc, **options)
    return record_fields(api)


def record_fields(api: Any) -> dict[str, t.TypeExpr]:
    record = api.type("Holder")
    assert isinstance(record, t.Record)
    return {f.name: f.type for f in record.fields}


def warned(diagnostics: Any) -> list[str]:
    return [str(d) for d in diagnostics if d.code == IGNORED]


def path_param(sibling: dict[str, Any], schemas: dict[str, Any], **options: object):
    param = {"name": "key", "in": "path", "required": True, "schema": sibling}
    paths = {"/trips/{key}": {"get": {**get()["/x"]["get"], "parameters": [param]}}}
    api, diagnostics = translate(v31(paths, schemas), **options)
    (operation,) = api.operations
    return api, operation, diagnostics


# ----------------------------------------------------------------- what is narrowed


def test_format_next_to_a_ref_marks_the_value_secret() -> None:
    sibling = {"$ref": "#/components/schemas/Key", "format": "password"}
    api, operation, diagnostics = path_param(sibling, {"Key": KEY})
    assert operation.params[0].type == t.Primitive(
        STRING, "password", t.Constraints(min_length=1, max_length=64)
    )
    assert operation_has_secret(api, operation)
    assert not warned(diagnostics)


@pytest.mark.parametrize(
    ("base", "sibling_format", "expected"),
    [
        (SECRET, "uuid", t.Primitive(STRING, "password")),  # never given up
        (
            {"type": "string", "format": "binary"},
            "password",
            t.Primitive(t.ScalarKind.BYTES, "password"),
        ),
        (
            {"type": "string", "format": "date"},
            "password",
            t.Primitive(t.ScalarKind.DATE, "password"),
        ),
    ],
)
def test_password_is_kept_and_the_scalar_kind_too(
    base: dict[str, Any], sibling_format: str, expected: t.TypeExpr
) -> None:
    sibling = {"$ref": "#/components/schemas/Base", "format": sibling_format}
    api, operation, _ = path_param(sibling, {"Base": base})
    assert operation.params[0].type == expected
    assert operation_has_secret(api, operation)


def test_bounds_and_types_intersect() -> None:
    schemas = {
        "Key": KEY,
        "Alias": {"$ref": "#/components/schemas/Key", "description": "plain alias"},
        "Count": {"type": "integer", "minimum": 0, "maximum": 10},
        "Num": {"type": "number"},
        "Free": {},
        "Holder": holder(
            short={"$ref": "#/components/schemas/Alias", "maxLength": 8, "minLength": 0},
            loose={"$ref": "#/components/schemas/Key", "maxLength": 100, "pattern": "^[a-z]+$"},
            when={"$ref": "#/components/schemas/Key", "format": "date"},
            count={"$ref": "#/components/schemas/Count", "minimum": 2, "maximum": 50},
            whole={"$ref": "#/components/schemas/Num", "type": "integer"},
            text={"$ref": "#/components/schemas/Free", "type": ["string", "null"]},
            # the reference admits no null, so a type list cannot add one
            strict={"$ref": "#/components/schemas/Key", "type": ["string", "null"], "format": "x"},
        ),
    }
    got = fields_of(v31(get(), schemas))
    bounded = t.Constraints(min_length=1, max_length=64)
    assert got == {
        "short": t.Primitive(STRING, None, t.Constraints(min_length=1, max_length=8)),
        "loose": t.Primitive(
            STRING, None, t.Constraints(min_length=1, max_length=64, pattern="^[a-z]+$")
        ),
        "when": t.Primitive(t.ScalarKind.DATE, "date", bounded),
        "count": t.Primitive(t.ScalarKind.INTEGER, None, t.Constraints(minimum=2, maximum=10)),
        "whole": t.Primitive(t.ScalarKind.INTEGER),
        "text": t.Nullable(t.Primitive(STRING)),
        "strict": t.Primitive(STRING, "x", bounded),
    }


def test_nullable_scalars_are_narrowed_and_keep_null_when_both_allow_it() -> None:
    schemas = {
        "Maybe": {"type": ["string", "null"]},
        "Via": {"$ref": "#/components/schemas/Maybe"},
        "Key": KEY,
        "Holder": holder(
            direct={"$ref": "#/components/schemas/Maybe", "format": "password"},
            via_alias={"$ref": "#/components/schemas/Via", "format": "password"},
            not_null={"$ref": "#/components/schemas/Maybe", "type": "string", "maxLength": 3},
            legacy={"$ref": "#/components/schemas/Key", "nullable": True, "maxLength": 3},
        ),
    }
    got = fields_of(v31(get(), schemas))
    secret = t.Nullable(t.Primitive(STRING, "password"))
    assert got["direct"] == secret
    assert got["via_alias"] == secret
    assert got["not_null"] == t.Primitive(STRING, None, t.Constraints(max_length=3))
    assert got["legacy"] == t.Nullable(
        t.Primitive(STRING, None, t.Constraints(min_length=1, max_length=3))
    )


def test_siblings_that_restate_the_reference_keep_its_name() -> None:
    schemas = {
        "Num": {"type": "number"},
        "Color": {"type": "string", "enum": ["red", "blue"]},
        "Base": {"type": "object", "properties": {"a": {"type": "string"}}},
        "Holder": holder(
            num={"$ref": "#/components/schemas/Num", "type": "number"},
            color={"$ref": "#/components/schemas/Color", "type": "string"},
            obj={"$ref": "#/components/schemas/Base", "type": "object"},
            noted={"$ref": "#/components/schemas/Num", "description": "x", "x-internal": True},
            secret={"$ref": "#/components/schemas/Secret", "format": "password"},
        ),
        "Secret": SECRET,
    }
    api, diagnostics = translate(v31(get(), schemas))
    assert record_fields(api) == {
        "num": t.Ref("Num"),
        "color": t.Ref("Color"),
        "obj": t.Ref("Base"),
        "noted": t.Ref("Num"),
        "secret": t.Ref("Secret"),
    }
    assert not warned(diagnostics)


def test_object_keywords_are_no_ops_next_to_a_scalar() -> None:
    sibling = {"$ref": "#/components/schemas/Key", "properties": {}, "format": "password"}
    api, operation, diagnostics = path_param(sibling, {"Key": KEY})
    assert operation_has_secret(api, operation)
    assert not warned(diagnostics)


# ------------------------------------------------------- what is reported and kept


@pytest.mark.parametrize("strict", [True, False])
@pytest.mark.parametrize("sibling", [{"enum": ["a"]}, {"not": {}}, {"enum": ["a"], "minLength": 2}])
def test_siblings_codapact_cannot_apply_keep_the_secret_reference(
    sibling: dict[str, Any], strict: bool
) -> None:
    ref = {"$ref": "#/components/schemas/Secret", **sibling}
    api, operation, diagnostics = path_param(ref, {"Secret": SECRET}, strict=strict)
    # the bound that can apply does (minLength), the rest is reported; masking survives
    assert operation.params[0].type in (
        t.Ref("Secret"),
        t.Primitive(STRING, "password", t.Constraints(min_length=2)),
    )
    assert operation_has_secret(api, operation)
    assert warned(diagnostics)


@pytest.mark.parametrize(
    ("schemas", "sibling"),
    [
        ({"Num": {"type": "number"}}, {"$ref": "#/components/schemas/Num", "type": "string"}),
        (
            {"Maybe": {"type": ["string", "null"]}},
            {"$ref": "#/components/schemas/Maybe", "type": "null"},
        ),
        ({"Any": {}}, {"$ref": "#/components/schemas/Any", "type": ["string", "integer"]}),
        (
            {"Color": {"type": "string", "enum": ["red"]}},
            {"$ref": "#/components/schemas/Color", "format": "password"},
        ),
        (
            {"Tags": {"type": "array", "items": {"type": "string"}}},
            {"$ref": "#/components/schemas/Tags", "minItems": 1},
        ),
        (
            {"Base": {"type": "object", "required": ["a"], "properties": {"a": SECRET}}},
            {"$ref": "#/components/schemas/Base", "properties": {"b": {}}, "required": ["b"]},
        ),
        (
            {"Picked": {"$ref": "#/components/schemas/Key", "enum": ["a"]}, "Key": KEY},
            {"$ref": "#/components/schemas/Picked", "minLength": 1},
        ),
        (
            {"A": {"$ref": "#/components/schemas/B"}, "B": {"$ref": "#/components/schemas/A"}},
            {"$ref": "#/components/schemas/A", "minLength": 1},
        ),
    ],
)
def test_unappliable_siblings_warn_and_keep_the_reference(
    schemas: dict[str, Any], sibling: dict[str, Any]
) -> None:
    result = openapi(v31(get(), {**schemas, "Holder": holder(k=sibling)}), strict=False)
    assert result.api is not None
    target = t.Ref(sibling["$ref"].rsplit("/", 1)[-1])
    assert record_fields(result.api)["k"] in (target, t.Nullable(target))
    assert warned(result.diagnostics)


def test_two_patterns_keep_the_referenced_one() -> None:
    schemas = {
        "Key": {"type": "string", "pattern": "^a"},
        "Holder": holder(k={"$ref": "#/components/schemas/Key", "pattern": "z$"}),
    }
    api, diagnostics = translate(v31(get(), schemas))
    assert record_fields(api) == {"k": t.Primitive(STRING, None, t.Constraints(pattern="^a"))}
    assert any("patterns" in w for w in warned(diagnostics))


def test_narrowing_adds_no_named_types() -> None:
    schemas = {"Key": KEY, "D": {"$ref": "#/components/schemas/Key", "maxLength": 3}, "D2": SECRET}
    api, _ = translate(v31(get(), schemas))
    assert api.type("D2") == t.Alias("D2", t.Primitive(STRING, "password"))
    assert {d.name for d in api.types} == {"Key", "D", "D2"}


def test_3_0_ignores_keywords_next_to_a_ref_and_says_so() -> None:
    k = {"$ref": "#/components/schemas/Key", "format": "password"}
    api, diagnostics = translate(spec(get(), {"Key": KEY, "Holder": holder(k=k)}))
    assert record_fields(api) == {"k": t.Ref("Key")}
    assert warned(diagnostics)


def test_3_0_still_honours_nullable_next_to_a_ref_with_other_keywords() -> None:
    k = {"$ref": "#/components/schemas/Key", "nullable": True, "format": "password"}
    api, _ = translate(spec(get(), {"Key": KEY, "Holder": holder(k=k)}))
    assert record_fields(api) == {"k": t.Nullable(t.Ref("Key"))}


def test_selected_operations_still_report_their_broken_components() -> None:
    broken = {"$ref": "#/components/schemas/Broken", "minLength": 1}
    param = {"name": "q", "in": "query", "schema": broken}
    paths = {
        "/x": {"get": {**get()["/x"]["get"], "parameters": [param]}},
        "/y": {"get": {"operationId": "other", "responses": {"204": {"description": "x"}}}},
    }
    doc = v31(paths, {"Broken": {"type": "object", "not": {}}})
    document = SourceDocument("t.json", json.dumps(doc).encode())
    result = OpenApiSource().parse(SourceInput(document, keep=lambda op: op.name == "op"))
    codes = {d.code for d in result.diagnostics}
    assert result.diagnostics.has_errors
    assert "openapi.select" in codes  # the selection really ran
    assert "model.outside-selection" not in codes


# ------------------------------------------------------------- reference syntax


def test_fragments_are_percent_decoded_once() -> None:
    schemas = {
        "Trip Key": KEY,
        "Wrap": holder(id={"type": "boolean"}),
        "Holder": holder(
            spaced={"$ref": "#/components/schemas/Trip%20Key"},
            slashed={"$ref": "#/components/schemas/Wrap%2Fproperties%2Fid"},
            leading={"$ref": "#%2Fcomponents%2Fschemas%2FWrap/properties/id"},
        ),
    }
    got = fields_of(v31(get(), schemas))
    assert got == {
        "spaced": t.Ref("TripKey"),
        "slashed": t.Primitive(t.ScalarKind.BOOLEAN),
        "leading": t.Primitive(t.ScalarKind.BOOLEAN),
    }


@pytest.mark.parametrize("ref", ["%23/components/schemas/Key", "#components/schemas/Key"])
def test_only_a_literal_hash_starts_a_local_pointer(ref: str) -> None:
    schemas = {"Key": KEY, "Holder": holder(k={"$ref": ref})}
    assert openapi(v31(get(), schemas)).diagnostics.has_errors


def test_remaining_scalar_shapes() -> None:
    schemas = {
        "Maybe": {"type": ["string", "null"]},
        "Legacy": {"type": "string", "nullable": True},
        "Free": {},
        "Yes": True,
        "Holder": holder(
            twice={"$ref": "#/components/schemas/Maybe", "nullable": True},
            legacy={"$ref": "#/components/schemas/Legacy", "format": "password"},
            untyped={"$ref": "#/components/schemas/Free", "format": "password"},
            true_schema={"$ref": "#/components/schemas/Yes", "type": "boolean"},
        ),
    }
    got = fields_of(v31(get(), schemas))
    assert got == {
        "twice": t.Nullable(t.Ref("Maybe")),
        "legacy": t.Nullable(t.Primitive(STRING, "password")),
        "untyped": t.Primitive(t.ScalarKind.ANY, "password"),
        "true_schema": t.Primitive(t.ScalarKind.BOOLEAN),
    }


def test_refined_scalar_chains_fold_and_keep_the_secret() -> None:
    schemas = {
        "Key": KEY,
        "Short": {"$ref": "#/components/schemas/Key", "maxLength": 9},
        "Hidden": {"$ref": "#/components/schemas/Short", "format": "password"},
        "Holder": holder(
            narrower={"$ref": "#/components/schemas/Short", "minLength": 2},
            secret={"$ref": "#/components/schemas/Short", "format": "password"},
            still_secret={"$ref": "#/components/schemas/Hidden", "maxLength": 4},
        ),
    }
    got = fields_of(v31(get(), schemas))
    assert got == {
        "narrower": t.Primitive(STRING, None, t.Constraints(min_length=2, max_length=9)),
        "secret": t.Primitive(STRING, "password", t.Constraints(min_length=1, max_length=9)),
        "still_secret": t.Primitive(STRING, "password", t.Constraints(min_length=1, max_length=4)),
    }


def test_a_password_that_cannot_be_applied_is_an_error_in_strict_mode() -> None:
    schemas = {
        "Color": {"type": "string", "enum": ["red"]},
        "Holder": holder(k={"$ref": "#/components/schemas/Color", "format": "password"}),
    }
    strict = openapi(v31(get(), schemas))
    assert any(
        "not masked" in str(d) for d in strict.diagnostics if d.code == "openapi.unsupported"
    )
    _, diagnostics = translate(v31(get(), schemas), strict=False)
    assert any("not masked" in w for w in warned(diagnostics))


def test_untyped_secrets_are_marked_and_restating_them_is_a_no_op() -> None:
    schemas = {
        "Secret": {"format": "password"},
        "Holder": holder(k={"$ref": "#/components/schemas/Secret", "format": "password"}),
    }
    api, diagnostics = translate(v31(get(), schemas))
    assert api.type("Secret") == t.Alias("Secret", t.Primitive(t.ScalarKind.ANY, "password"))
    assert record_fields(api) == {"k": t.Ref("Secret")}
    assert not warned(diagnostics)


@pytest.mark.parametrize(
    "sibling",
    [
        {"type": "object", "properties": {"a": SECRET}, "required": ["a"]},
        {"properties": {"a": SECRET}},
        {"type": "array", "minItems": 1},
    ],
)
def test_object_and_array_keywords_on_an_untyped_target_are_reported(
    sibling: dict[str, Any],
) -> None:
    schemas = {"Free": {}, "Holder": holder(k={"$ref": "#/components/schemas/Free", **sibling})}
    api, diagnostics = translate(v31(get(), schemas), strict=False)
    assert record_fields(api) == {"k": t.Ref("Free")}
    assert warned(diagnostics)


def test_conflicting_formats_keep_the_referenced_kind() -> None:
    schemas = {
        "Blob": {"type": "string", "format": "binary"},
        "Holder": holder(k={"$ref": "#/components/schemas/Blob", "format": "uuid"}),
    }
    api, diagnostics = translate(v31(get(), schemas))
    assert record_fields(api) == {"k": t.Primitive(t.ScalarKind.BYTES, "binary")}
    assert any("conflicts" in w for w in warned(diagnostics))


def test_named_anchors_degrade_in_lenient_mode() -> None:
    schemas = {"Key": KEY, "Holder": holder(k={"$ref": "#myAnchor"}, ok={"type": "string"})}
    assert openapi(v31(get(), schemas)).diagnostics.has_errors
    result = openapi(v31(get(), schemas), strict=False)
    assert result.api is not None
    assert record_fields(result.api)["ok"] == t.Primitive(STRING)


def test_implicit_discriminator_tags_use_decoded_names() -> None:
    dog = {"type": "object", "properties": {"kind": {"type": "string"}}}
    schemas = {
        "Dog": dog,
        "Cat": dog,
        "Pet": {
            "oneOf": [{"$ref": "#/components/schemas/%44og"}, {"$ref": "#/components/schemas/Cat"}],
            "discriminator": {"propertyName": "kind"},
        },
    }
    api, _ = translate(v31(get(), schemas))
    pet = api.type("Pet")
    assert isinstance(pet, t.Union)
    assert [v.tag for v in pet.variants] == ["Dog", "Cat"]


# ------------------------------------------------- Codex review pass 4, one test each


def test_untyped_secret_containers_are_masked_whole() -> None:
    api, operation, _ = path_param(
        {"$ref": "#/components/schemas/Free", "format": "password"}, {"Free": {}}
    )
    secret = operation.params[0].type
    assert redact(api, secret, {"a": "b"}) == "***"
    assert redact(api, secret, ["a", "b"]) == "***"
    assert redact(api, secret, "plain") == "***"


def test_a_container_type_with_a_password_is_not_a_success() -> None:
    sibling = {"$ref": "#/components/schemas/Free", "type": "array", "format": "password"}
    schemas = {"Free": {}, "Holder": holder(k=sibling)}
    strict = openapi(v31(get(), schemas))
    assert any(
        "not masked" in str(d) for d in strict.diagnostics if d.code == "openapi.unsupported"
    )


def test_restated_passwords_follow_the_translated_target() -> None:
    schemas = {
        "Flag": {"type": "boolean", "format": "password"},
        "Secret": SECRET,
        "Wrapped": {"allOf": [{"$ref": "#/components/schemas/Secret"}]},
        "Holder": holder(
            flag={"$ref": "#/components/schemas/Flag", "format": "password"},
            wrapped={"$ref": "#/components/schemas/Wrapped", "format": "password"},
        ),
    }
    api, diagnostics = translate(v31(get(), schemas))
    assert api.type("Flag") == t.Alias("Flag", t.Primitive(t.ScalarKind.BOOLEAN, "password"))
    assert record_fields(api) == {"flag": t.Ref("Flag"), "wrapped": t.Ref("Wrapped")}
    assert not warned(diagnostics)


def test_a_narrowed_away_legacy_null_stays_away() -> None:
    schemas = {
        "Legacy": {"type": "string", "nullable": True},
        "Holder": holder(k={"$ref": "#/components/schemas/Legacy", "type": "string"}),
    }
    assert fields_of(v31(get(), schemas)) == {"k": t.Primitive(STRING)}


def test_bounds_on_an_untyped_target_are_reported() -> None:
    schemas = {
        "Free": {},
        "Holder": holder(k={"$ref": "#/components/schemas/Free", "minLength": 4}),
    }
    api, diagnostics = translate(v31(get(), schemas))
    assert record_fields(api) == {"k": t.Ref("Free")}
    assert warned(diagnostics)


def test_scalar_no_ops_fold_through_alias_chains() -> None:
    schemas = {
        "Key": KEY,
        "Str": {"$ref": "#/components/schemas/Key", "minItems": 1},
        "Holder": holder(k={"$ref": "#/components/schemas/Str", "format": "password"}),
    }
    got = fields_of(v31(get(), schemas))
    assert got == {"k": t.Primitive(STRING, "password", t.Constraints(min_length=1, max_length=64))}


def test_explicit_discriminator_mappings_match_encoded_references() -> None:
    dog = {"type": "object", "properties": {"kind": {"type": "string"}}}
    schemas = {
        "Dog": dog,
        "Cat": dog,
        "Pet": {
            "oneOf": [
                {"$ref": "#/components/schemas/%44og"},
                {"$ref": "#/components/schemas/Cat"},
            ],
            "discriminator": {
                "propertyName": "kind",
                "mapping": {"canine": "#/components/schemas/Dog"},
            },
        },
    }
    api, _ = translate(v31(get(), schemas))
    pet = api.type("Pet")
    assert isinstance(pet, t.Union)
    assert [v.tag for v in pet.variants] == ["canine", "Cat"]


def test_chain_conflicts_are_reported_once_where_they_arise() -> None:
    schemas = {
        "A": {"type": "string", "pattern": "^a"},
        "B": {"$ref": "#/components/schemas/A", "pattern": "z$"},
        "C": {"$ref": "#/components/schemas/B", "maxLength": 3},
        "D": {"$ref": "#/components/schemas/C", "minLength": 1},
    }
    _, diagnostics = translate(v31(get(), schemas))
    conflicts = [d for d in diagnostics if "patterns" in str(d)]
    assert [d.location for d in conflicts] == ["components.schemas.B"]


def test_all_of_over_an_alias_cycle_is_unsupported_not_a_hang() -> None:
    schemas = {
        "A": {"$ref": "#/components/schemas/B"},
        "B": {"$ref": "#/components/schemas/A"},
        "C": {"allOf": [{"$ref": "#/components/schemas/A"}, {"type": "object"}]},
    }
    assert openapi(v31(get(), schemas)).diagnostics.has_errors


# ------------------------------------------------- Codex review pass 5, one test each


def test_the_internal_marker_cannot_come_from_the_contract() -> None:
    schemas = {
        "Holder": holder(k={"$ref": "#/components/schemas/Fake", "format": "password"}),
        "Fake": {"type": "string", "x-codapact-secret": True},
    }
    got = fields_of(v31(get(), schemas))
    assert got == {"k": t.Primitive(STRING, "password")}


@pytest.mark.parametrize("holder_first", [True, False])
def test_restated_passwords_do_not_depend_on_component_order(holder_first: bool) -> None:
    restating = holder(k={"$ref": "#/components/schemas/Wrapped", "format": "password"})
    parts = {
        "Secret": SECRET,
        "Wrapped": {"allOf": [{"$ref": "#/components/schemas/Secret"}]},
        "Multi": {"type": ["integer", "string"], "format": "password"},
    }
    schemas = {"Holder": restating, **parts} if holder_first else {**parts, "Holder": restating}
    api, diagnostics = translate(v31(get(), schemas))
    assert record_fields(api) == {"k": t.Ref("Wrapped")}
    assert not warned(diagnostics)


def test_a_union_whose_every_variant_is_masked_counts_as_masked() -> None:
    schemas = {
        "Multi": {"type": ["integer", "string"], "format": "password"},
        "Holder": holder(k={"$ref": "#/components/schemas/Multi", "format": "password"}),
    }
    api, diagnostics = translate(v31(get(), schemas))
    assert record_fields(api) == {"k": t.Ref("Multi")}
    assert not warned(diagnostics)


def test_alias_chains_fold_like_direct_refinements() -> None:
    schemas = {
        "Free": {},
        "Str": {"$ref": "#/components/schemas/Free", "type": "string", "minItems": 1},
        "Multi": {"type": ["integer", "string"]},
        "Plain": {"$ref": "#/components/schemas/Multi", "description": "just a name"},
        "Holder": holder(
            via_str={"$ref": "#/components/schemas/Str", "format": "password"},
            via_plain={
                "$ref": "#/components/schemas/Plain",
                "type": "string",
                "format": "password",
            },
            direct={"$ref": "#/components/schemas/Multi", "type": "string", "format": "password"},
        ),
    }
    secret = t.Primitive(STRING, "password")
    assert fields_of(v31(get(), schemas)) == {
        "via_str": secret,
        "via_plain": secret,
        "direct": secret,
    }


def test_long_alias_chains_reuse_folded_suffixes() -> None:
    schemas: dict[str, Any] = {"S0": {"type": "string", "maxLength": 1000}}
    for n in range(1, 300):
        schemas[f"S{n}"] = {"$ref": f"#/components/schemas/S{n - 1}", "maxLength": 1000 - n}
    api, _ = translate(v31(get(), schemas))
    assert api.type("S299") == t.Alias(
        "S299", t.Primitive(STRING, None, t.Constraints(max_length=701))
    )


@pytest.mark.parametrize(
    "schemas",
    [
        {"Holder": holder(k={"$ref": "#/components/schemas/Holder", "format": "password"})},
        {
            "Color": {"type": "string", "enum": ["red"]},
            "Short": {"$ref": "#/components/schemas/Color", "maxLength": 3},
            "Holder": holder(k={"$ref": "#/components/schemas/Short", "format": "password"}),
        },
    ],
)
def test_passwords_on_targets_that_cannot_hold_one_are_reported(schemas: dict[str, Any]) -> None:
    assert openapi(v31(get(), schemas)).diagnostics.has_errors
    result = openapi(v31(get(), schemas), strict=False)
    assert any("not masked" in w for w in warned(result.diagnostics))


# ------------------------------------------------- Codex review pass 6, one test each


@pytest.mark.parametrize("base_first", [True, False])
def test_type_only_siblings_translate_nothing_ahead_of_time(base_first: bool) -> None:
    base = {
        "type": "object",
        "properties": {"child": {"$ref": "#/components/schemas/Child", "type": "object"}},
    }
    child = {"allOf": [{"$ref": "#/components/schemas/Base"}, {"properties": {"n": {}}}]}
    schemas = {"Base": base, "Child": child} if base_first else {"Child": child, "Base": base}
    api, _ = translate(v31(get(), schemas))
    assert isinstance(api.type("Child"), t.Record)


def test_long_chains_declared_in_reverse_do_not_recurse() -> None:
    schemas: dict[str, Any] = {}
    for n in range(299, 0, -1):
        schemas[f"S{n}"] = {"$ref": f"#/components/schemas/S{n - 1}", "maxLength": 1000 - n}
    schemas["S0"] = {"type": "string", "maxLength": 1000}
    schemas["Holder"] = holder(k={"$ref": "#/components/schemas/S299", "format": "password"})
    got = fields_of(v31(get(), schemas))
    assert got == {"k": t.Primitive(STRING, "password", t.Constraints(max_length=701))}


def test_self_referencing_unions_end() -> None:
    schemas = {
        "U": {"oneOf": [{"$ref": "#/components/schemas/U"}, {"type": "string"}]},
        "Holder": holder(k={"$ref": "#/components/schemas/U", "format": "password"}),
    }
    result = openapi(v31(get(), schemas), strict=False)
    assert any("not masked" in w for w in warned(result.diagnostics))


def test_scalar_unions_and_container_keywords_narrow_through_aliases() -> None:
    schemas = {
        "Multi": {"type": ["integer", "string"]},
        "Same": {"$ref": "#/components/schemas/Multi", "type": ["integer", "string"]},
        "Nums": {"type": ["integer", "number"]},
        "Closed": {"type": "string", "additionalProperties": False},
        "Holder": holder(
            same={"$ref": "#/components/schemas/Same", "type": "string", "format": "password"},
            nums={"$ref": "#/components/schemas/Nums", "type": "number", "format": "password"},
            closed={"$ref": "#/components/schemas/Closed", "format": "password"},
        ),
    }
    assert fields_of(v31(get(), schemas)) == {
        "same": t.Primitive(STRING, "password"),
        "nums": t.Primitive(t.ScalarKind.FLOAT, "password"),
        "closed": t.Primitive(STRING, "password"),
    }


def test_an_alias_s_own_nullability_is_not_restated_away() -> None:
    schemas = {
        "Color": {"type": "string", "enum": ["red"]},
        "MaybeColor": {"$ref": "#/components/schemas/Color", "type": ["string", "null"]},
        "Holder": holder(k={"$ref": "#/components/schemas/MaybeColor", "type": "string"}),
    }
    _, diagnostics = translate(v31(get(), schemas))
    assert any("Holder" in w and "type" in w for w in warned(diagnostics))


def test_mask_checks_end_on_cycles_and_true_schemas() -> None:
    schemas = {
        "A": {"$ref": "#/components/schemas/B"},
        "B": {"$ref": "#/components/schemas/A"},
        "Yes": True,
        "Holder": holder(
            cyc={"$ref": "#/components/schemas/A", "format": "password"},
            yes={"$ref": "#/components/schemas/Yes", "format": "password"},
        ),
    }
    result = openapi(v31(get(), schemas), strict=False)
    assert result.api is not None
    got = record_fields(result.api)
    assert got["cyc"] == t.Ref("A")
    assert got["yes"] == t.Primitive(t.ScalarKind.ANY, "password")


# ------------------------------------------------- Codex review pass 7, one test each


def test_enums_marked_password_do_not_count_as_masked() -> None:
    schemas = {
        "Color": {"type": "string", "enum": ["red"], "format": "password"},
        "Holder": holder(k={"$ref": "#/components/schemas/Color", "format": "password"}),
    }
    assert any("not masked" in str(d) for d in openapi(v31(get(), schemas)).diagnostics)


def test_passwords_inside_dropped_siblings_are_not_lost_silently() -> None:
    base = {"type": "object", "properties": {"key": {"type": "string"}}}
    sibling = {"$ref": "#/components/schemas/Base", "properties": {"key": SECRET}}
    schemas = {"Base": base, "Holder": holder(k=sibling)}
    strict = openapi(v31(get(), schemas))
    assert any(
        "not masked" in str(d) for d in strict.diagnostics if d.code == "openapi.unsupported"
    )


def test_untyped_passwords_survive_bounds_that_cannot_apply() -> None:
    sibling = {"$ref": "#/components/schemas/Free", "format": "password", "minLength": 4}
    api, operation, diagnostics = path_param(sibling, {"Free": {}})
    assert operation.params[0].type == t.Primitive(t.ScalarKind.ANY, "password")
    assert operation_has_secret(api, operation)
    assert any("minLength" in w for w in warned(diagnostics))


def test_on_demand_record_errors_stay_with_their_component() -> None:
    record = {"type": "object", "properties": {"bad": {"type": "object", "not": {}}}}
    paths = {
        "/x": {
            "get": {
                **get()["/x"]["get"],
                "parameters": [
                    {"name": "q", "in": "query", "schema": {"$ref": "#/components/schemas/Rec"}}
                ],
            }
        },
        "/y": {"get": {"operationId": "other", "responses": {"204": {"description": "x"}}}},
    }
    schemas = {
        "Wrapper": {"allOf": [{"$ref": "#/components/schemas/Rec"}, {"type": "object"}]},
        "Rec": record,
    }
    document = SourceDocument("t.json", json.dumps(v31(paths, schemas)).encode())
    result = OpenApiSource().parse(SourceInput(document, keep=lambda op: op.name == "op"))
    assert result.diagnostics.has_errors  # Rec's error is reported for the selected op


def test_reverse_declared_chains_fold_each_link_once(monkeypatch: pytest.MonkeyPatch) -> None:
    schemas: dict[str, Any] = {}
    for n in range(199, 0, -1):
        schemas[f"S{n}"] = {"$ref": f"#/components/schemas/S{n - 1}", "maxLength": 1000 - n}
    schemas["S0"] = {"type": "string"}
    translator = _Translator(v31(get(), schemas), strict=True, diagnostics=Diagnostics())
    calls = 0
    original = translator.fold_step

    def counted(*args: Any) -> Any:
        nonlocal calls
        calls += 1
        return original(*args)

    monkeypatch.setattr(translator, "fold_step", counted)
    translator.translate()
    assert calls < 2 * len(schemas)


def test_all_of_over_itself_is_unsupported() -> None:
    schemas = {"Node": {"allOf": [{"$ref": "#/components/schemas/Node"}, {"type": "object"}]}}
    assert openapi(v31(get(), schemas)).diagnostics.has_errors


# ------------------------------------------------- Codex review pass 8, one test each
# Masking is now verified on the translated type, so these follow from one rule.


def test_a_oneof_secret_that_translates_unmasked_is_reported() -> None:
    oneof = {"type": "string", "format": "password", "oneOf": [{"minLength": 1}, {"maxLength": 9}]}
    schemas = {
        "Odd": oneof,
        "Holder": holder(k={"$ref": "#/components/schemas/Odd", "format": "password"}),
    }
    result = openapi(v31(get(), schemas))
    if result.api is not None and _masks_field(result.api):
        return  # the translation masks it after all: nothing to report
    assert any("not masked" in str(d) for d in result.diagnostics)


def _masks_field(api: Any) -> bool:
    from codapact.runtime.redact import has_secret

    return has_secret(api, record_fields(api)["k"])


def test_dropped_properties_that_reference_a_secret_are_reported() -> None:
    base = {"type": "object", "properties": {"pin": {"type": "string"}}}
    sibling = {
        "$ref": "#/components/schemas/Base",
        "properties": {"pin": {"$ref": "#/components/schemas/Secret"}},
    }
    schemas = {"Base": base, "Secret": SECRET, "Holder": holder(k=sibling)}
    assert any("not masked" in str(d) for d in openapi(v31(get(), schemas)).diagnostics)


def test_literal_values_that_look_like_schemas_are_not_secrets() -> None:
    sibling = {"$ref": "#/components/schemas/Base", "const": {"format": "password"}}
    schemas = {"Base": {"type": "object"}, "Holder": holder(k=sibling)}
    api, diagnostics = translate(v31(get(), schemas))
    assert not any("not masked" in w for w in warned(diagnostics))


def test_dropped_properties_already_masked_by_the_target_pass() -> None:
    base = {"type": "object", "properties": {"pin": SECRET}}
    sibling = {"$ref": "#/components/schemas/Base", "properties": {"pin": SECRET}}
    api, diagnostics = translate(v31(get(), {"Base": base, "Holder": holder(k=sibling)}))
    assert record_fields(api) == {"k": t.Ref("Base")}
    assert not any("not masked" in w for w in warned(diagnostics))


def test_numeric_enums_keep_their_password_marker() -> None:
    schemas = {
        "Code": {"type": "number", "enum": [1, 2], "format": "password"},
        "Holder": holder(k={"$ref": "#/components/schemas/Code", "format": "password"}),
    }
    api, diagnostics = translate(v31(get(), schemas))
    assert not any("not masked" in w for w in warned(diagnostics))


def test_selected_wrappers_report_errors_of_records_they_flatten() -> None:
    record = {"type": "object", "properties": {"bad": {"type": "object", "not": {}}}}
    param = {"name": "q", "in": "query", "schema": {"$ref": "#/components/schemas/Wrapper"}}
    paths = {
        "/x": {"get": {**get()["/x"]["get"], "parameters": [param]}},
        "/y": {"get": {"operationId": "other", "responses": {"204": {"description": "x"}}}},
    }
    schemas = {
        "Wrapper": {"allOf": [{"$ref": "#/components/schemas/Rec"}, {"type": "object"}]},
        "Rec": record,
    }
    document = SourceDocument("t.json", json.dumps(v31(paths, schemas)).encode())
    result = OpenApiSource().parse(SourceInput(document, keep=lambda op: op.name == "op"))
    codes = {d.code for d in result.diagnostics}
    assert result.diagnostics.has_errors
    assert "model.outside-selection" not in codes


def test_unselected_password_errors_stay_outside_the_selection() -> None:
    schemas = {
        "Color": {"type": "string", "enum": ["red"]},
        "Unused": holder(k={"$ref": "#/components/schemas/Color", "format": "password"}),
    }
    paths = {"/x": {"get": get()["/x"]["get"]}}
    document = SourceDocument("t.json", json.dumps(v31(paths, schemas)).encode())
    result = OpenApiSource().parse(SourceInput(document, keep=lambda op: True))
    assert not result.diagnostics.has_errors
    assert any(d.code == "model.outside-selection" for d in result.diagnostics)


def test_remaining_reference_edges() -> None:
    unresolved = {"Holder": holder(k={"$ref": "#/components/schemas/Nope"})}
    assert openapi(v31(get(), unresolved)).diagnostics.has_errors
    tags = {"type": "array", "items": {"type": "string"}}
    dangling = {"$ref": "#/components/schemas/Tags", "properties": {"a": {"$ref": "#/nope"}}}
    listed = {"$ref": "#/components/schemas/Tags", "properties": {"a": SECRET}}
    schemas = {"Tags": tags, "Holder": holder(dangling=dangling, listed=listed)}
    result = openapi(v31(get(), schemas))
    reported = [d.location for d in result.diagnostics if "not masked" in str(d)]
    assert reported == ["components.schemas.Holder.properties.listed.properties.a"]


# ------------------------------------------------- Codex review pass 9, one test each


def test_dropped_passwords_are_checked_at_their_own_field() -> None:
    base = {"type": "object", "properties": {"token": SECRET, "pin": {"type": "string"}}}
    sibling = {"$ref": "#/components/schemas/Base", "properties": {"pin": SECRET}}
    schemas = {"Base": base, "Holder": holder(k=sibling)}
    reported = [
        d.location for d in openapi(v31(get(), schemas)).diagnostics if "not masked" in str(d)
    ]
    assert reported == ["components.schemas.Holder.properties.k.properties.pin"]


def test_property_names_that_look_like_keywords_are_still_fields() -> None:
    base = {"type": "object", "properties": {"default": {"type": "string"}}}
    sibling = {"$ref": "#/components/schemas/Base", "properties": {"default": SECRET}}
    schemas = {"Base": base, "Holder": holder(k=sibling)}
    assert any("not masked" in str(d) for d in openapi(v31(get(), schemas)).diagnostics)


@pytest.mark.parametrize("base_first", [True, False])
def test_flattened_records_report_for_selected_wrappers_in_any_order(base_first: bool) -> None:
    color = {"type": "string", "enum": ["red"]}
    base = holder(k={"$ref": "#/components/schemas/Color", "format": "password"})
    wrapper = {"allOf": [{"$ref": "#/components/schemas/Base"}, {"type": "object"}]}
    parts = {"Base": base, "Wrapper": wrapper} if base_first else {"Wrapper": wrapper, "Base": base}
    param = {"name": "q", "in": "query", "schema": {"$ref": "#/components/schemas/Wrapper"}}
    paths = {"/x": {"get": {**get()["/x"]["get"], "parameters": [param]}}}
    doc = v31(paths, {"Color": color, **parts})
    document = SourceDocument("t.json", json.dumps(doc).encode())
    result = OpenApiSource().parse(SourceInput(document, keep=lambda op: True))
    assert any(
        "not masked" in str(d) for d in result.diagnostics if d.code == "openapi.unsupported"
    )


def test_unused_definitions_next_to_a_ref_are_not_secrets() -> None:
    sibling = {"$ref": "#/components/schemas/Base", "$defs": {"unused": SECRET}}
    schemas = {"Base": {"type": "object"}, "Holder": holder(k=sibling)}
    assert not any("not masked" in str(d) for d in openapi(v31(get(), schemas)).diagnostics)


def test_an_alias_cycle_is_not_masked() -> None:
    schemas = {
        "A": {"$ref": "#/components/schemas/B"},
        "B": {"$ref": "#/components/schemas/A"},
        "Holder": holder(k={"$ref": "#/components/schemas/A", "format": "password"}),
    }
    assert any("not masked" in str(d) for d in openapi(v31(get(), schemas)).diagnostics)


def test_nested_dropped_passwords() -> None:
    nested = {"type": "object", "properties": {"b": SECRET}}
    base = {
        "type": "object",
        "properties": {
            "masked": nested,
            "plain": {"type": "object", "properties": {"b": {"type": "string"}}},
            "tags": {"type": "array", "items": SECRET},
            "bag": {"type": "object", "additionalProperties": SECRET},
        },
    }
    dog = {"type": "object", "properties": {"kind": {"type": "string"}}}
    ref = "#/components/schemas/Base"
    schemas = {
        "Base": base,
        "Dog": dog,
        "Pet": {
            "oneOf": [{"$ref": "#/components/schemas/Dog"}, {"$ref": "#/components/schemas/Dog"}]
        },
        "Tags": {"type": "array", "items": {"type": "string"}},
        "Holder": holder(
            ok={"$ref": ref, "properties": {"masked": {"properties": {"b": SECRET}}}},
            bad={"$ref": ref, "properties": {"plain": {"properties": {"b": SECRET}}}},
            listed={"$ref": ref, "properties": {"tags": {"items": SECRET}}},
            mapped={"$ref": ref, "properties": {"bag": {"additionalProperties": SECRET}}},
            pet={"$ref": "#/components/schemas/Pet", "properties": {"kind": SECRET}},
            items={"$ref": "#/components/schemas/Tags", "items": SECRET},
        ),
    }
    reported = {
        d.location.rsplit("Holder.properties.", 1)[-1]
        for d in openapi(v31(get(), schemas)).diagnostics
        if "not masked" in str(d)
    }
    assert reported == {"bad.properties.plain", "pet.properties.kind", "items"}
