from __future__ import annotations

import dataclasses

import pytest

from codapact.commands.derive import classify, derive_commands
from codapact.commands.model import ArgKind
from codapact.core.diagnostics import Diagnostics
from codapact.core.naming import Name
from codapact.model import CursorPagination, HttpBinding, Literal, Record, Ref
from codapact.model.api import CustomBinding
from codapact.model.types import TypeExpr
from codapact.shaping.engine import Shaper
from codapact.surface.derive import SurfaceOptions, derive_surface
from tests.support import library_api, petstore_api

PAGINATE = {
    "paginate": {
        "operations": ["list_pets"],
        "param": "cursor",
        "next": "next_cursor",
        "items": "items",
    }
}


def shape(*steps):
    result = Shaper().apply(petstore_api(), list(steps))
    assert result.api is not None, list(result.diagnostics)
    return result


# ---------------------------------------------------------------- shaping


def test_select_filters_and_prunes() -> None:
    result = shape(
        {"select": {"include": [{"tag": "pets", "read_only": True}], "exclude": ["get_*"]}}
    )
    assert [op.name for op in result.api.operations] == ["list_pets"]
    assert "Error" in result.report[0]["removed_types"]
    assert {t.name for t in result.api.types} == {"Owner", "Pet", "PetPage", "PetStatus"}


def test_select_everything_away_is_an_error() -> None:
    result = Shaper().apply(petstore_api(), [{"select": {"exclude": ["*"]}}])
    assert result.api is None and result.diagnostics.has_errors


def test_rename_everything_keeps_wire_names() -> None:
    result = shape(
        {
            "rename": {
                "operations": {"health": "ping"},
                "types": {"Pet": "Animal2"},
                "fields": {"Animal2.tag": "label"},
                "params": {"get_pet.pet_id": "id"},
            }
        }
    )
    api = result.api
    assert api.operation("ping")
    animal = api.type("Animal2")
    assert isinstance(animal, Record)
    label = next(f for f in animal.fields if f.name == "label")
    assert label.wire == "tag"
    get_pet = api.operation("get_pet")
    assert get_pet.result == Ref("Animal2")
    binding = get_pet.binding(HttpBinding)
    assert binding is not None and binding.params[0].param == "id"
    assert binding.params[0].wire_name == "petId"


def test_rename_unknown_is_an_error() -> None:
    result = Shaper().apply(petstore_api(), [{"rename": {"types": {"Nope": "X"}}}])
    assert result.api is None


def test_group_by_tag_path_and_explicit() -> None:
    by_tag = shape({"group": {"by": "tag"}}).api
    assert by_tag.operation("list_pets").namespace == ("pets",)
    assert by_tag.operation("health").namespace == ()
    by_path = shape({"group": {"by": "path", "operations": {"health": "admin.system"}}}).api
    assert by_path.operation("health").namespace == ("admin", "system")


def test_paginate_validates_paths() -> None:
    api = shape(PAGINATE).api
    assert api.operation("list_pets").pagination == CursorPagination(
        "cursor", ("next_cursor",), ("items",)
    )
    bad = Shaper().apply(petstore_api(), [{"paginate": {**PAGINATE["paginate"], "items": "nope"}}])
    assert bad.api is None and any(d.code == "shape.paginate" for d in bad.diagnostics)


@pytest.mark.parametrize(
    "steps",
    [[{"teleport": {}}], [{"select": {}, "rename": {}}], [{"group": {"by": "color"}}], ["select"]],
)
def test_invalid_steps(steps) -> None:
    result = Shaper().apply(petstore_api(), steps)
    assert result.api is None and result.diagnostics.has_errors


# ---------------------------------------------------------------- surface


def test_surface_groups_trims_and_flattens() -> None:
    api = shape({"group": {"by": "tag"}}, PAGINATE).api
    surface = derive_surface(api)
    assert surface.root.methods[0].name == Name.parse("health")
    pets = surface.root.children[0]
    assert [m.name.snake for m in pets.methods] == ["list", "create", "get", "delete"]
    create = pets.methods[1]
    assert [(p.name.snake, p.source.param, p.source.field) for p in create.params] == [
        ("name", "body", "name"),
        ("tag", "body", "tag"),
        ("status", "body", "status"),
    ]
    assert pets.methods[0].paging is not None and pets.methods[0].paging.item == Ref("Pet")


def test_surface_options_disable_policies() -> None:
    api = shape({"group": {"by": "tag"}}).api
    surface = derive_surface(api, SurfaceOptions(flatten_body=False, trim_namespace=False))
    pets = surface.root.children[0]
    assert pets.methods[1].name.snake == "create_pet"
    assert [p.name.snake for p in pets.methods[1].params] == ["body"]
    with pytest.raises(Exception, match="unknown surface options"):
        SurfaceOptions.from_config({"color": True})


def test_trim_keeps_names_that_would_collide() -> None:
    api = shape(
        {"rename": {"operations": {"get_pet": "pet", "health": "pets_health"}}},
        {"group": {"operations": {"*": "pets"}}},
    ).api
    surface = derive_surface(api)
    names = [m.name.snake for m in surface.root.children[0].methods]
    assert "health" in names and len(set(names)) == len(names)


# ---------------------------------------------------------------- commands


def test_names_generated_code_would_mix_up_are_refused() -> None:
    def problems(*steps) -> list[str]:
        diagnostics = Diagnostics()
        derive_surface(shape(*steps).api, SurfaceOptions(trim_namespace=False), diagnostics)
        return [d.message for d in diagnostics]

    groups = {"list_pets": "reports.daily", "delete_pet": "reports_daily"}
    assert "need the same class name" in problems({"group": {"operations": groups}})[0]
    helper = {"rename": {"operations": {"delete_pet": "list_pets_iter"}}}
    assert problems(helper) == []
    assert "also makes list_pets_iter" in problems(PAGINATE, helper)[0]


def test_commands_mirror_the_library_surface() -> None:
    api = shape({"group": {"by": "tag"}}, PAGINATE).api
    surface = derive_surface(api)
    tree = derive_commands(api, surface, program="pet-cli")
    assert tree.program.kebab == "pet-cli" and tree.env_prefix == "PET_CLI"
    paths = [tuple(n.kebab for n in command.method_path) for _, command in tree.root.walk()]
    library = [tuple(n.kebab for n in path + (m.name,)) for path, m in surface.root.walk()]
    assert paths == library
    listing = tree.root.groups[0].commands[0]
    assert listing.paginated
    kinds = {a.flag.kebab: a.kind for a in listing.args}
    assert kinds == {"limit": ArgKind.SCALAR, "cursor": ArgKind.SCALAR, "status": ArgKind.REPEATED}
    create = tree.root.groups[0].commands[1]
    status = next(a for a in create.args if a.flag.kebab == "status")
    assert status.kind is ArgKind.ENUM and status.choices == ("available", "pending", "sold")


def test_classify_complex_types_as_json() -> None:
    api = library_api(documents=False)
    add = api.operation("add_book")
    assert classify(api, add.params[0].type)[0] is ArgKind.JSON


def _flags(rename: dict[str, str], *steps) -> tuple[list[str], tuple[str, ...]]:
    api = shape({"rename": {"params": rename}}, *steps).api
    tree = derive_commands(api, derive_surface(api), diagnostics=Diagnostics())
    command = next(c for _, c in tree.root.walk() if c.name.snake == "list_pets")
    return [a.flag.kebab for a in command.args], command.shadows


def test_global_option_names_stay_and_are_shadowed() -> None:
    flags, shadows = _flags({"list_pets.limit": "output"})
    assert flags[0] == "output" and shadows == ("output",)
    flags, shadows = _flags({"list_pets.limit": "version"})
    assert flags[0] == "version" and shadows == ()


def test_boolean_negation_does_not_collide() -> None:
    from codapact.model import Primitive, ScalarKind

    api = shape(
        {
            "rename": {
                "params": {
                    "list_pets.limit": "verbose",
                    "list_pets.cursor": "arg_no_verbose",
                    "list_pets.status": "no_verbose",
                }
            }
        }
    ).api
    op = api.operation("list_pets")
    flag = Primitive(ScalarKind.BOOLEAN)
    params = tuple(
        dataclasses.replace(p, type=flag) if p.name == "verbose" else p for p in op.params
    )
    api = dataclasses.replace(
        api,
        operations=tuple(
            dataclasses.replace(o, params=params) if o.name == "list_pets" else o
            for o in api.operations
        ),
    )
    tree = derive_commands(api, derive_surface(api), diagnostics=Diagnostics())
    command = next(c for _, c in tree.root.walk() if c.name.snake == "list_pets")
    flags = [a.flag.kebab for a in command.args]
    assert flags == ["verbose", "arg-no-verbose", "arg-arg-no-verbose"]


def _clear_flags(
    types: dict[str, TypeExpr],
    location: str = "body",
    media: str | None = "application/json",
    *,
    required: frozenset[str] = frozenset(),
    path: str = "/pets",
    paging: bool = False,
    custom: bool = False,
    second: str = "clear_note",
) -> dict[str, str | None]:
    """Derive ``list_pets`` with ``limit`` renamed to ``note`` and ``cursor`` to ``clear_note``.

    ``types`` replaces parameter types, ``location`` places every parameter.
    """
    from codapact.model import Alias, Nullable, ParamLocation, Primitive, ScalarKind, Variant
    from codapact.model import Union as UnionDef

    del Nullable, Primitive, ScalarKind
    steps = [{"rename": {"params": {"list_pets.limit": "note", "list_pets.cursor": second}}}]
    if paging:
        steps.insert(0, PAGINATE)
    api = shape(*steps).api
    op = api.operation("list_pets")
    params = tuple(
        dataclasses.replace(
            p, type=types.get(p.name, p.type), required=p.name in required or p.required
        )
        for p in op.params
    )
    binding = op.binding(HttpBinding)
    assert binding is not None
    placed = dataclasses.replace(
        binding,
        path=path,
        request_media_type=media,
        params=tuple(
            dataclasses.replace(h, location=ParamLocation(location)) for h in binding.params
        )
        if location != "mixed"
        else tuple(
            dataclasses.replace(
                h, location=ParamLocation.PATH if h.param == "note" else ParamLocation.BODY
            )
            for h in binding.params
        ),
    )
    api = dataclasses.replace(
        api,
        types=(
            *api.types,
            Alias("MaybeText", types["note"]) if "note" in types else Alias("MaybeText", Ref("x")),
            UnionDef("TextOrNothing", (Variant(Ref("MaybeText")), Variant(Ref("Pet")))),
        ),
        operations=tuple(
            dataclasses.replace(
                o, params=params, bindings=(CustomBinding("rpc"), placed) if custom else (placed,)
            )
            if o.name == "list_pets"
            else o
            for o in api.operations
        ),
    )
    tree = derive_commands(api, derive_surface(api), diagnostics=Diagnostics())
    command = next(c for _, c in tree.root.walk() if c.name.snake == "list_pets")
    return {a.flag.kebab: a.clear.kebab if a.clear else None for a in command.args}


def test_nullable_body_options_get_a_clear_flag_that_does_not_collide() -> None:
    from codapact.model import Nullable, Primitive, ScalarKind

    note = Nullable(Primitive(ScalarKind.STRING))
    found = _clear_flags({"note": note, "status": Ref("MaybeText")})
    # The cursor param's own name is --clear-note, so note gets no clear flag and no
    # parameter is renamed: an existing invocation keeps its meaning.
    assert found == {"note": None, "clear-note": None, "status": "clear-status"}
    found = _clear_flags({"note": note}, second="memo")
    assert found == {"note": "clear-note", "memo": None, "status": None}
    # Nor when its name begins another parameter's flag: --clear-note abbreviated
    # --clear-note-text before, and keeps doing so.
    found = _clear_flags({"note": note}, second="clear_note_text")
    assert found == {"note": None, "clear-note-text": None, "status": None}
    # A null literal, and a union with a null-admitting variant, also admit null.
    found = _clear_flags({"note": Literal(None), "status": Ref("TextOrNothing")}, second="memo")
    assert found == {"note": "clear-note", "memo": None, "status": "clear-status"}
    # A body value whose type does not admit null gets no clear flag.
    assert _clear_flags({"note": note})["status"] is None


def test_clear_flags_only_where_the_request_can_carry_null() -> None:
    from codapact.model import Nullable, Primitive, ScalarKind

    note = Nullable(Primitive(ScalarKind.STRING))
    unclearable = {"note": None, "clear-note": None, "status": None}
    assert _clear_flags({"note": note}, "query") == unclearable
    assert _clear_flags({"note": note}, "header") == unclearable
    assert _clear_flags({"note": note}, media="application/x-www-form-urlencoded") == unclearable
    json_api = _clear_flags({"note": note}, media="application/vnd.api+json", second="memo")
    assert json_api["note"] == "clear-note"
    # The parameter pagination advances treats null as "first page": no clear flag.
    cursor: dict[str, TypeExpr] = {"note": note, "memo": note}
    assert _clear_flags(cursor, second="memo")["memo"] == "clear-memo"
    assert _clear_flags(cursor, paging=True, second="memo")["memo"] is None
    # The any scalar takes JSON null directly, so it gets no extra flag.
    assert _clear_flags({"note": Primitive(ScalarKind.ANY)}) == unclearable
    # A positional path parameter emits no clear flag, so it reserves no name either.
    found = _clear_flags(
        {"note": note}, "mixed", required=frozenset({"note"}), path="/pets/{limit}"
    )
    assert found == {"note": None, "clear-note": None, "status": None}
    # A custom protocol's placeholder path input stays positional, as before: no clear flag.
    found = _clear_flags(
        {"note": note}, "mixed", required=frozenset({"note"}), path="/pets/{limit}", custom=True
    )
    assert found["note"] is None


def test_reserved_flags_are_prefixed() -> None:
    assert _flags({"list_pets.limit": "help"})[0][0] == "arg-help"
    assert _flags({"list_pets.limit": "all"})[0][0] == "all"
    assert _flags({"list_pets.limit": "all"}, PAGINATE)[0][0] == "arg-all"


@pytest.mark.parametrize(
    ("steps", "code"),
    [
        ([{"select": {"include": "x"}}], "shape.config"),
        ([{"select": {"include": [3]}}], "shape.config"),
        ([{"select": {"include": [{"colour": "x"}]}}], "shape.config"),
        ([{"rename": {"things": {}}}], "shape.config"),
        ([{"rename": {"operations": {"nope": "x"}}}], "shape.rename.unknown"),
        ([{"rename": {"fields": {"Pet.nope": "x"}}}], "shape.rename.unknown"),
        ([{"rename": {"params": {"get_pet.nope": "x"}}}], "shape.rename.unknown"),
        ([{"paginate": {"operations": ["list_pets"], "style": "page", "items": "items"}}], None),
        ([{"paginate": {"operations": ["list_pets"], "items": ""}}], "shape.config"),
        ([{"paginate": {"operations": ["get_pet"], "next": "id", "items": "name"}}], None),
        ([{"paginate": {"operations": ["list_pets"], "next": "items.x", "items": "items"}}], None),
    ],
)
def test_transform_config_errors(steps, code) -> None:
    result = Shaper().apply(petstore_api(), steps)
    assert result.api is None
    if code:
        assert any(d.code == code for d in result.diagnostics)


def test_selectors_and_renames_by_every_key() -> None:
    steps = [
        {
            "select": {
                "include": [
                    {"tag": "pets", "kind": "query", "read_only": True, "namespace": "*"},
                    {"name": "create_*"},
                    "nothing_*",
                ]
            }
        },
        {"rename": {"params": {"get_pet.pet_id": "id", "list_pets.cursor": "after"}}},
        {
            "paginate": {
                "operations": ["list_pets"],
                "style": "offset",
                "param": "limit",
                "limit_param": "limit",
                "items": "items",
            }
        },
        {"paginate": {"operations": ["nothing"], "next": "a", "items": "b"}},
        {"group": {"by": "path", "operations": {"create_*": "admin.pets"}}},
    ]
    result = Shaper().apply(petstore_api(), steps)
    assert result.api is not None, [str(d) for d in result.diagnostics]
    names = {op.name for op in result.api.operations}
    assert names == {"list_pets", "get_pet", "create_pet"}
    assert [p.name for p in result.api.operation("get_pet").params] == ["id"]
    assert result.api.operation("create_pet").namespace == ("admin", "pets")
    codes = {d.code for d in result.diagnostics}
    assert {"shape.select.unmatched", "shape.paginate.unmatched"} <= codes
