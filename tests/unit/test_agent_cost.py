"""What agents need to call a command well: one describe, pick keys, flags by name."""

from __future__ import annotations

import argparse
import copy
import dataclasses
import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

import pytest

from codapact.commands.derive import derive_commands
from codapact.core.diagnostics import Diagnostics
from codapact.core.errors import CodapactError
from codapact.model.api import Api
from codapact.model.migrations import migrate
from codapact.model.serialize import dumps, loads
from codapact.model.types import Record, Ref
from codapact.model.validate import validate
from codapact.runtime.cli import CliParser, CliRuntime
from codapact.runtime.cli_tools import (
    Leaf,
    command_paths,
    describe_command,
    json_schema,
    leaves,
    pick_keys,
)
from codapact.runtime.codec import Codec
from codapact.runtime.errors import ValidationError
from codapact.runtime.mcp_tools import build_tools
from codapact.runtime.picking import Shape, picker
from codapact.shaping.transforms import Rename
from codapact.sources.base import SourceInput
from codapact.sources.loader import SourceDocument
from codapact.sources.openapi import OpenApiSource
from codapact.surface.derive import derive_surface
from codapact.targets.python.e2e import _NONE, sample
from tests.support import generate_contract, import_generated, openapi

pytestmark = pytest.mark.unit

TEXT = {"type": "string"}


def _object(**properties: Any) -> dict[str, Any]:
    return {"type": "object", "properties": properties}


def _body(schema: dict[str, Any]) -> dict[str, Any]:
    return {"required": True, "content": {"application/json": {"schema": schema}}}


def _ok(schema: dict[str, Any]) -> dict[str, Any]:
    return {"200": {"description": "", "content": {"application/json": {"schema": schema}}}}


TASK = {"$ref": "#/components/schemas/Task"}
ADD = {
    **_object(
        line={**TEXT, "description": "A line. Send this or `title`"},
        title=TEXT,
        projectId={**TEXT, "description": "Where. Not `sectionId`, or ``projectId``"},
        sectionId={**TEXT, "description": "`projectId` again: `projectId`, `unknown`"},
    ),
    "anyOf": [{"required": ["line"]}, {"required": ["title"]}],
}
MARK = {
    **_object(all=TEXT, x=TEXT, y=TEXT),
    "anyOf": [{"required": ["all"]}, {"required": ["x", "y"]}],
}
DOC: dict[str, Any] = {
    "openapi": "3.0.3",
    "info": {"title": "Tasks", "version": "1"},
    "servers": [{"url": "https://tasks.example.com"}],
    "components": {"schemas": {"Task": _object(id=TEXT, title=TEXT, owner=_object(name=TEXT))}},
    "paths": {
        "/tasks": {
            "get": {
                "operationId": "listTasks",
                "tags": ["tasks"],
                "parameters": [{"name": "query", "in": "query", "schema": TEXT}],
                "responses": _ok(
                    _object(data=_object(tasks={"type": "array", "items": TASK}, title=TEXT))
                ),
            },
            "post": {
                "operationId": "addTask",
                "tags": ["tasks"],
                "description": "Sent to `projectId`.",
                "requestBody": _body(ADD),
                "responses": _ok(TASK),
            },
        },
        "/notes": {
            "get": {
                "operationId": "listNotes",
                "tags": ["notes"],
                "responses": _ok({"type": "array", "items": TEXT}),
            }
        },
        "/marks": {
            "post": {
                "operationId": "addMark",
                "tags": ["marks"],
                "requestBody": _body(MARK),
                "responses": _ok(TASK),
            }
        },
    },
}


@pytest.fixture(scope="module")
def cli(tmp_path_factory: pytest.TempPathFactory) -> Any:
    root = tmp_path_factory.mktemp("tasks")
    contract = root / "openapi.json"
    contract.write_text(json.dumps(DOC), encoding="utf-8")
    generate_contract(
        contract,
        root / "out",
        package="agent_tasks",
        shape=[{"group": {"by": "tag"}}],
        targets=("python", "python-cli"),
    )
    return import_generated(root / "out/python/src", "agent_tasks")[1]


def _run(cli: Any, *argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = cli.main(list(argv))
        except SystemExit as stop:  # argparse reports usage errors this way
            code = int(stop.code or 0)
    return code, out.getvalue(), err.getvalue()


def _names(cli: Any, *words: str) -> list[str]:
    code, out, err = _run(cli, "describe", *words)
    assert code == 0, err
    return [entry["command"] for entry in json.loads(out)]


def _add(schema: dict[str, Any], **schemas: Any) -> Api:
    doc = copy.deepcopy(DOC)
    doc["components"]["schemas"].update(schemas)
    doc["paths"]["/tasks"]["post"]["requestBody"] = _body(schema)
    found: Any = openapi(doc)
    return found.api


def _groups(schema: dict[str, Any], **schemas: Any) -> tuple[tuple[str, ...], ...]:
    return _record(_add(schema, **schemas)).requires_one_of


def _record(api: Api) -> Record:
    kind = api.operation("add_task").params[0].type
    assert isinstance(kind, Ref)
    found = api.type(kind.name)
    assert isinstance(found, Record)
    return found


# ---------------------------------------------------------------- describe


def test_describe_takes_several_commands_and_groups(cli: Any) -> None:
    both = ["tasks list", "notes list"]
    assert _names(cli, "tasks", "list", "notes", "list") == both
    assert _names(cli, "tasks list", "notes list") == both
    assert _names(cli, "tasks", "notes", "tasks", "list") == [
        "tasks list",
        "tasks add",
        "notes list",
    ]


def test_describe_one_command_stays_one_object(cli: Any) -> None:
    for words in (["tasks", "add"], ["tasks add"]):
        _, out, _ = _run(cli, "describe", *words)
        assert json.loads(out)["command"] == "tasks add"


@pytest.mark.parametrize(
    ("words", "named"),
    [(["tasks", "nope"], "tasks nope"), (["tasks", "list", "notes", "x"], "notes x")],
)
def test_describe_names_what_matches_nothing(cli: Any, words: list[str], named: str) -> None:
    code, _, err = _run(cli, "describe", *words)
    assert code == 2 and f"no command matches '{named}'" in err


def test_describe_lists_the_keys_pick_takes(cli: Any) -> None:
    _, out, _ = _run(cli, "describe", "tasks", "notes")
    found = {entry["command"]: entry.get("pick_keys") for entry in json.loads(out)}
    # The envelope has a title too, and --pick title would take that one.
    assert found["tasks list"] == ["id", "owner"]
    assert found["tasks add"] == ["id", "title", "owner"]
    assert found["notes list"] is None
    _, everything, _ = _run(cli, "describe")
    assert "pick_keys" not in json.loads(everything)["commands"][0]


def _whole(api: Api, expr: Any, depth: int = 0) -> Any:
    """A result with every declared key, as the library returns it."""
    shape = Shape(api, [expr])
    if depth > 5:
        return None
    if shape.lists:
        return [_whole(api, shape.lists[0].item, depth + 1)]
    if shape.records:
        return {f.name: _whole(api, f.type, depth + 1) for f in shape.records[0].fields}
    return {} if shape.values else "x"


def _listing(schema: dict[str, Any]) -> Api:
    doc = copy.deepcopy(DOC)
    doc["paths"]["/tasks"]["get"]["responses"] = _ok(schema)
    found: Any = openapi(doc)
    return found.api


def _picks(api: Api, operation: str) -> list[str]:
    """The keys ``pick_keys`` lists, after --pick took them all from a whole result."""
    keys = pick_keys(api, operation)
    chosen = picker(",".join(keys), lambda: api, operation)
    if chosen is not None:
        picked = chosen.result(_whole(api, api.operation(operation).result))  # else PickError
        first = picked[0] if isinstance(picked, list) else picked
        assert list(first) == keys
    return keys


FLAGS = dict.fromkeys(("a", "b", "c"), TEXT)
ROWS = {"type": "array", "items": TASK}


@pytest.mark.parametrize(
    ("schema", "keys"),
    [
        (TASK, ["id", "title", "owner"]),
        (ROWS, ["id", "title", "owner"]),
        (_object(data=TASK), ["id", "title", "owner"]),
        (_object(**FLAGS, rows=ROWS), ["id", "title", "owner"]),
        (_object(data=_object(task=TASK, n=TEXT)), ["id", "title", "owner"]),
        (_object(data=TASK, n=TEXT), ["data.id", "data.title", "data.owner", "n"]),
        (
            _object(data=ROWS, notes={"type": "array", "items": TEXT}),
            ["data[].id", "data[].title", "data[].owner", "notes"],
        ),
        (_object(**FLAGS, other=TASK), ["a", "b", "c", "other"]),
        (_object(x=TASK, y=TASK), ["x", "y"]),
        (
            _object(idCount=TEXT, items={"type": "array", "items": _object(id=TEXT, idcount=TEXT)}),
            ["id"],  # --pick reads idcount as the envelope's idCount
        ),
        (_object(tags={"type": "array", "items": TEXT}), ["tags"]),
    ],
)
def test_pick_keys_are_keys_pick_takes(schema: dict[str, Any], keys: list[str]) -> None:
    assert _picks(_listing(schema), "list_tasks") == keys


@pytest.mark.parametrize("name", ["ynab/openapi.yaml", "pokeapi/openapi.yml"])
def test_every_listed_key_of_real_contracts_works(name: str) -> None:
    path = Path(__file__).parents[1] / "fixtures/corpus" / name
    document = SourceDocument(path.name, path.read_bytes())
    found: Any = OpenApiSource().parse(SourceInput(document, options={"strict": False}))
    for operation in found.api.operations:
        _picks(found.api, operation.name)


def test_describe_counts_the_keys_it_leaves_out() -> None:
    api = _listing(_object(**{f"k{n}": TEXT for n in range(33)}))
    parser = argparse.ArgumentParser()
    parser.set_defaults(meta={"operation": "list_tasks"})
    entry = describe_command("x", Leaf(("list",), parser, ""), api=api, pick=True)
    assert len(entry["pick_keys"]) == 30 and "..." not in entry["pick_keys"]
    assert entry["pick_keys_left_out"] == 3


# ---------------------------------------------------------------- flags by name


def test_descriptions_add_the_flag_of_an_argument_spelled_differently(cli: Any) -> None:
    _, out, _ = _run(cli, "describe", "tasks", "add")
    entry = json.loads(out)
    docs = {a["flag"]: a.get("description") for a in entry["arguments"]}
    assert docs["--line"] == "A line. Send this or `title`"
    assert docs["--project-id"] == "Where. Not `sectionId` (--section-id), or ``projectId``"
    assert docs["--section-id"] == "`projectId` (--project-id) again: `projectId`, `unknown`"
    assert entry["description"] == "Sent to `projectId` (--project-id)."


def test_an_ambiguous_name_gets_no_flag() -> None:
    doc = copy.deepcopy(DOC)
    text = {"schema": TEXT, "description": "Look up by `id`."}
    doc["paths"] = {
        "/tasks/{id}": {
            "get": {
                "operationId": "getTask",
                "parameters": [
                    {"name": "id", "in": "path", "required": True, **text},
                    {"name": "id", "in": "query", **text},
                ],
                "responses": _ok(TASK),
            }
        }
    }
    found: Any = openapi(doc)
    tree = derive_commands(found.api, derive_surface(found.api))
    ((_, command),) = tree.root.walk()
    assert len(command.args) == 2
    assert {arg.docs for arg in command.args} == {"Look up by `id`."}


# ---------------------------------------------------------------- requires_one_of


def test_a_tool_call_names_its_own_arguments(cli: Any) -> None:
    parser = cli.build_parser()
    tools = {tool.name: tool for tool in build_tools(parser, cli.RUNTIME.model())}
    args = tools["tasks_add"].namespace({}, argparse.Namespace())
    error = ValidationError("add_task.body", "is required")
    failure = cli.RUNTIME.failure(error, args)
    assert failure.message == "invalid input: requires line or title"


def test_any_of_required_keeps_a_flag_per_field(cli: Any) -> None:
    _, out, _ = _run(cli, "describe", "tasks", "add")
    assert json.loads(out)["requires_one_of"] == [["--line", "--title"]]
    for argv in ([], ["--project-id", "7"]):
        code, _, err = _run(cli, "tasks", "add", *argv, "--dry-run")
        assert code == 2 and err.rstrip().endswith("requires --line or --title")
    code, out, _ = _run(cli, "tasks", "add", "--title", "x", "--dry-run")
    assert code == 0 and json.loads(out)["body"] == {"title": "x"}


@pytest.mark.parametrize(
    ("alternatives", "groups"),
    [
        ([["a"], ["b"]], (("a", "b"),)),
        ([["a", "b"], ["c_d"]], (("a", "c_d"), ("b", "c_d"))),
        ([["a"], ["a", "b"]], (("a",),)),
        ([["a"], []], ()),
        ([["a"], ["undeclared"]], ()),
        ([["a", "b", "cD"]] * 4, ()),  # 81 combinations: left to the API
    ],
)
@pytest.mark.parametrize("key", ["anyOf", "oneOf"])
def test_alternatives_of_required_fields(
    key: str, alternatives: list[list[str]], groups: tuple[tuple[str, ...], ...]
) -> None:
    wire = [[{"c_d": "cD"}.get(name, name) for name in names] for names in alternatives]
    schema = {**_object(a=TEXT, b=TEXT, cD=TEXT), key: [{"required": names} for names in wire]}
    assert _groups(schema) == groups


def test_groups_stay_off_a_shared_schema() -> None:
    need = [{"required": ["id"]}, {"required": ["title"]}]
    api = _add({**_object(id=TEXT, title=TEXT), "oneOf": need, "anyOf": [TASK]})
    task = api.type("Task")
    assert isinstance(task, Record) and task.requires_one_of == ()


def test_a_required_field_settles_its_group() -> None:
    schema = {
        **_object(a=TEXT, b=TEXT),
        "required": ["a"],
        "anyOf": [{"required": ["a"]}, {"required": ["b"]}],
    }
    assert _groups(schema) == ()


def test_record_groups_survive_serialization_and_bind_the_encoder() -> None:
    api = _add(ADD)
    assert loads(dumps(api)) == api
    kind = api.operation("add_task").params[0].type
    codec = Codec(api)
    assert codec.encode({"title": "x"}, kind) == {"title": "x"}
    with pytest.raises(ValidationError, match="needs at least one of line, title"):
        codec.encode({"project_id": "7"}, kind)
    assert codec.decode({"projectId": "7"}, kind) == {"project_id": "7"}  # the API's business
    assert list(sample(api, kind)) == ["line"]


def test_json_schema_states_the_groups() -> None:
    api = _add({**ADD, "anyOf": [{"required": ["line", "title"]}, {"required": ["sectionId"]}]})
    kind = api.operation("add_task").params[0].type
    (definition,) = json_schema(api, kind, inputs=True)["$defs"].values()
    assert definition["allOf"] == [
        {"anyOf": [{"required": ["line"]}, {"required": ["section_id"]}]},
        {"anyOf": [{"required": ["title"]}, {"required": ["section_id"]}]},
    ]
    api = _add(ADD)
    (definition,) = json_schema(api, kind, inputs=True)["$defs"].values()
    assert definition["anyOf"] == [{"required": ["line"]}, {"required": ["title"]}]
    (definition,) = json_schema(api, kind)["$defs"].values()
    assert "anyOf" not in definition


def test_model_checks_group_names_and_migrates() -> None:
    assert migrate({"model_version": 4, "name": "x"}, target=5) == {
        "model_version": 5,
        "name": "x",
    }
    api = _add(ADD)
    name = _record(api).name
    renamed = Rename().apply(api, {"fields": {f"{name}.line": "text"}}, Diagnostics()).api
    assert _record(renamed).requires_one_of == (("text", "title"),)
    bad = dataclasses.replace(_record(api), requires_one_of=(("nope",),))
    types = tuple(bad if t.name == name else t for t in api.types)
    assert not validate(api).has_errors
    assert validate(dataclasses.replace(api, types=types)).has_errors


def test_one_field_may_meet_several_groups(cli: Any) -> None:
    assert _groups(MARK) == (("all", "x"), ("all", "y"))
    api = _add(MARK)
    assert list(sample(api, api.operation("add_task").params[0].type)) == ["all"]
    bundle = Path(cli.__file__).parents[2] / "tests/e2e.json"
    cases = json.loads(bundle.read_text(encoding="utf-8"))
    assert ["marks", "add", "--all", "sample"] in _lists(cases)


def _lists(node: Any) -> list[list[str]]:
    """Every list of strings in ``node``."""
    if isinstance(node, list) and all(isinstance(item, str) for item in node):
        return [node]
    children = node.values() if isinstance(node, dict) else node if isinstance(node, list) else ()
    return [found for child in children for found in _lists(child)]


def test_a_sample_skips_a_field_it_cannot_fill() -> None:
    hard = {**TEXT, "pattern": "^q{40}$"}
    need = [{"required": ["a"]}, {"required": ["b"]}]
    for other, expected in ((TEXT, ["b"]), (hard, None)):
        api = _add({**_object(a=hard, b=other), "anyOf": need})
        found = sample(api, api.operation("add_task").params[0].type)
        assert found is _NONE if expected is None else list(found) == expected


def test_all_of_keeps_the_groups_of_its_members() -> None:
    part = {**_object(a=TEXT, bC=TEXT), "anyOf": [{"required": ["a"]}, {"required": ["bC"]}]}
    more = _object(other=TEXT)
    assert _groups({"allOf": [part, more]}) == (("a", "b_c"),)
    assert _groups({"allOf": [more, {"$ref": "#/components/schemas/Part"}]}, Part=part) == (
        ("a", "b_c"),
    )
    assert _groups({"allOf": [part, more, {"required": ["a"]}]}) == ()


def test_groups_of_a_wrapped_record_and_examples(tmp_path: Path) -> None:
    doc = copy.deepcopy(DOC)
    inner = {
        **_object(other=TEXT, enabled={"type": "boolean"}, name=TEXT),
        "anyOf": [{"required": ["enabled"]}, {"required": ["name"]}],
    }
    wrapper = {**_object(data=inner), "required": ["data"]}
    doc["paths"]["/tasks"]["post"]["requestBody"] = _body(wrapper)
    doc["paths"]["/find"] = {
        "get": {
            "operationId": "findTasks",
            "tags": ["tasks"],
            "requestBody": _body(MARK),
            "responses": _ok(TASK),
        }
    }
    contract = tmp_path / "openapi.json"
    contract.write_text(json.dumps(doc), encoding="utf-8")
    shape = [{"group": {"by": "tag"}}]
    targets = ("python", "python-cli")
    generate_contract(contract, tmp_path, package="wrapped", shape=shape, targets=targets)
    cli = import_generated(tmp_path / "python/src", "wrapped")[1]
    _, out, _ = _run(cli, "describe", "tasks", "add")
    assert json.loads(out)["requires_one_of"] == [["--enabled", "--name"]]
    code, _, err = _run(cli, "tasks", "add", "--other", "x", "--dry-run")
    assert code == 2 and "requires --enabled or --name" in err
    _, out, _ = _run(cli, "tasks", "add", "--help")
    assert "tasks add --enabled\n" in out  # a switch takes no value
    # A smoke test runs commands bare, which this one refuses.
    bundle = json.loads((tmp_path / "python/tests/e2e.json").read_text(encoding="utf-8"))
    assert "tasks find" not in [case["name"] for case in bundle["smoke"]]
    _, out, _ = _run(cli, "marks", "add", "--help")
    assert "marks add --all ALL\n" in out  # one option meets both groups


# ---------------------------------------------------------------- --query is now --extract


@pytest.mark.parametrize(
    "argv",
    [
        ["--query", "data", "notes", "list"],
        ["--query=data", "notes", "list"],
        ["notes", "list", "--query", "data"],
        ["--query=data", "tasks", "list", "--query", "x"],  # the second is the API's own
    ],
)
def test_the_old_name_of_extract_says_the_new_one(cli: Any, argv: list[str]) -> None:
    code, _, err = _run(cli, *argv)
    assert code == 2 and "--query is now --extract" in err


def test_an_api_parameter_named_query_is_only_that(cli: Any) -> None:
    _, out, _ = _run(cli, "describe", "tasks", "list")
    assert "shadowed_globals" not in json.loads(out)
    code, out, _ = _run(cli, "tasks", "list", "--query", "x", "--extract", "a", "--dry-run")
    assert code == 0 and json.loads(out)["url"].endswith("/tasks?query=x")
    code, _, err = _run(cli, "tasks", "lst", "--query", "x")
    assert code == 2 and "did you mean 'list'" in err


def _parser(*paths: str, **options: dict[str, Any]) -> CliParser:
    """A CLI with a command per path, whose arguments ``options`` lists."""
    root = CliParser("x")
    groups: dict[str, Any] = {"": root.add_subparsers(dest="command", metavar="COMMAND")}
    for path in paths:
        *group, name = path.split()
        key = " ".join(group)
        if key not in groups:
            parent = groups[""].add_parser(key, help=key)
            groups[key] = parent.add_subparsers(dest=key, metavar="COMMAND")
        command = groups[key].add_parser(name, help=name)
        command.set_defaults(handler=print)
        for option, settings in options.get(name, {}).items():
            command.add_argument(option, **settings)
    return root


def _refusal(parser: CliParser, *argv: str) -> str:
    runtime = CliRuntime("x", "X", {})
    err = io.StringIO()
    with redirect_stderr(err), pytest.raises(SystemExit):
        runtime.parse(parser, list(argv))
    return err.getvalue()


@pytest.mark.parametrize("old", [["--query", "id"], ["--query=id"]])
def test_the_old_name_is_no_abbreviation_of_an_api_option(old: list[str]) -> None:
    parser = _parser("things search", search={"--query-string": {}})
    assert "--query is now --extract" in _refusal(parser, "things", "search", *old)
    args = CliRuntime("x", "X", {}).parse(parser, ["things", "search", "--query-s", "id"])
    assert args.query_string == "id"


def test_a_bad_value_of_the_apis_own_query_gets_no_rename_hint() -> None:
    parser = _parser("things search", search={"--query": {"choices": ["yes", "no"]}})
    err = _refusal(parser, "things", "search", "--query", "foo")
    assert "invalid choice" in err and "--extract" not in err


def test_command_paths_survive_a_command_named_like_a_group() -> None:
    parser = _parser("projects things", "projects list", "things search")
    shown = list(leaves(parser))

    def split(*words: str) -> list[str]:
        return [" ".join(path) for path in command_paths(parser, shown, words)]

    assert split("projects", "things search") == ["projects", "things search"]
    assert split("projects", "things", "search") == ["projects", "things search"]
    assert split("projects", "things") == ["projects things"]
    assert split("projects things", "things") == ["projects things", "things"]
    assert split(*["projects", "list"] * 1500) == ["projects list"]
    with pytest.raises(CodapactError, match="'projects things nope'"):
        split("projects", "things", "nope")
