"""What agents need to call a command well: one describe, pick keys, flags by name."""

from __future__ import annotations

import copy
import dataclasses
import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

import pytest

from codapact.core.diagnostics import Diagnostics
from codapact.model.api import Api
from codapact.model.migrations import migrate
from codapact.model.serialize import dumps, loads
from codapact.model.types import Record, Ref
from codapact.model.validate import validate
from codapact.runtime.cli_tools import json_schema, pick_keys
from codapact.runtime.codec import Codec
from codapact.runtime.errors import ValidationError
from codapact.shaping.transforms import Rename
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


def _add(schema: dict[str, Any]) -> Api:
    doc = copy.deepcopy(DOC)
    doc["paths"]["/tasks"]["post"]["requestBody"] = _body(schema)
    found: Any = openapi(doc)
    return found.api


def _groups(schema: dict[str, Any]) -> tuple[tuple[str, ...], ...]:
    return _record(_add(schema)).requires_one_of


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


def test_pick_keys_opens_named_envelopes_only_and_cuts_long_lists() -> None:
    def keys(schema: dict[str, Any]) -> list[str]:
        doc = copy.deepcopy(DOC)
        doc["paths"]["/tasks"]["get"]["responses"] = _ok(schema)
        found: Any = openapi(doc)
        return pick_keys(found.api, "list_tasks")

    flags = dict.fromkeys(("a", "b", "c"), TEXT)
    assert keys(_object(**flags, data=TASK)) == ["id", "title", "owner"]
    assert keys(_object(**flags, other=TASK)) == ["a", "b", "c", "other"]
    long = keys(_object(**{f"k{n}": TEXT for n in range(40)}))
    assert len(long) == 31 and long[-1] == "..."


# ---------------------------------------------------------------- flags by name


def test_descriptions_add_the_flag_of_an_argument_spelled_differently(cli: Any) -> None:
    _, out, _ = _run(cli, "describe", "tasks", "add")
    entry = json.loads(out)
    docs = {a["flag"]: a.get("description") for a in entry["arguments"]}
    assert docs["--line"] == "A line. Send this or `title`"
    assert docs["--project-id"] == "Where. Not `sectionId` (--section-id), or ``projectId``"
    assert docs["--section-id"] == "`projectId` (--project-id) again: `projectId`, `unknown`"
    assert entry["description"] == "Sent to `projectId` (--project-id)."


# ---------------------------------------------------------------- requires_one_of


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
