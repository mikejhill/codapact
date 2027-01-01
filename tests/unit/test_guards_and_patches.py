"""``--read-only``, ``--slim``, guarded switches, and ``patch:`` on a source."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest

from codapact.core.errors import ConfigError
from codapact.pipeline import patch
from codapact.pipeline.config import ProjectConfig
from codapact.pipeline.defaults import default_registry
from codapact.pipeline.pipeline import Pipeline
from codapact.runtime.picking import drop_keys
from tests.support import import_generated
from tests.unit.test_multi_source import TICKETS, _data, _run, _write

pytestmark = pytest.mark.unit


@pytest.fixture
def cli(tmp_path: Path) -> Any:
    _write(tmp_path)
    data = _data()
    data["cli"]["slim"] = ["self", "avatarUrls"]
    data["cli"]["default_persona"] = None
    del data["cli"]["default_persona"]
    data["sources"][0]["patch"] = [
        {"op": "add", "path": "/paths/~1tickets/get/parameters", "value": [
            {"name": "state", "in": "query", "schema": {"type": "object"}}
        ]},
        {"op": "replace", "path": "/paths/~1tickets/get/parameters/0/schema",
         "value": {"type": "string"}},
    ]  # fmt: skip
    result = Pipeline(default_registry()).run(ProjectConfig.from_data(data, base=tmp_path))
    assert not result.diagnostics.has_errors, [str(d) for d in result.diagnostics]
    _, module = import_generated(tmp_path / "py" / "src", "site_cli")
    return module


def test_patch_fixes_a_parameter_type(cli: Any) -> None:
    code, out, _ = _run(cli, "--dry-run", "tickets", "tickets", "list", "--state", "active")
    assert code == 0 and "state=active" in out


def test_read_only_refuses_writes(cli: Any, tmp_path: Path) -> None:
    code, _, err = _run(cli, "--read-only", "tickets", "tickets", "delete", "1", "--yes")
    assert code == 2 and "read-only mode is on" in err
    code, _, err = _run(
        cli, "tickets", "tickets", "delete", "1", "--yes", env={"SITE_READ_ONLY": "1"}
    )
    assert code == 2 and "tickets tickets delete changes data" in err
    settings = tmp_path / "s.json"
    settings.write_text(json.dumps({"read_only": True}), encoding="utf-8")
    code, _, err = _run(cli, "--config", str(settings), "tickets", "tickets", "delete", "1", "-y")
    assert code == 2
    code, out, _ = _run(cli, "--read-only", "--dry-run", "tickets", "tickets", "delete", "1")
    assert code == 0 and "DELETE" in out
    code, out, _ = _run(cli, "--read-only", "--dry-run", "tickets", "tickets", "list")
    assert code == 0
    code, _, _ = _run(
        cli, "--dry-run", "tickets", "tickets", "delete", "1", env={"SITE_READ_ONLY": "0"}
    )
    assert code == 0


def test_slim_option_and_environment(cli: Any) -> None:
    code, out, _ = _run(cli, "--help")
    assert "--slim" in out and "--read-only" in out
    code, out, _ = _run(cli, "describe", "--brief")
    env = json.loads(out)
    assert code == 0 and env


def test_slim_drops_keys_at_any_depth() -> None:
    value = {"self": "u", "fields": {"assignee": {"avatarUrls": {}, "name": "a"}}, "list": [
        {"self": "x", "id": 1}
    ]}  # fmt: skip
    assert drop_keys(value, ("self", "avatarUrls")) == {
        "fields": {"assignee": {"name": "a"}},
        "list": [{"id": 1}],
    }
    assert drop_keys(value, ()) is value


def test_slim_applies_to_results(cli: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    class Tickets:
        def list(self, **_: Any) -> dict[str, Any]:
            return {"key": "T-1", "self": "https://x", "user": {"avatarUrls": {"a": 1}, "n": 1}}

    class Client:
        def __init__(self, **_: Any) -> None:
            self.tickets = type("NS", (), {"tickets": Tickets()})()

    monkeypatch.setattr(cli, "Client", Client)
    code, out, err = _run(cli, "--slim", "tickets", "tickets", "list")
    assert code == 0, err
    assert json.loads(out) == {"key": "T-1", "user": {"n": 1}}
    code, out, _ = _run(cli, "tickets", "tickets", "list")
    assert "self" in json.loads(out)
    code, out, _ = _run(cli, "-o", "jsonl", "tickets", "tickets", "list", env={"SITE_SLIM": "1"})
    assert json.loads(out) == {"key": "T-1", "user": {"n": 1}}


def test_abbreviated_allow_private_is_refused(cli: Any) -> None:
    code, _, err = _run(cli, "tickets", "tickets", "get", "1", "--all")
    assert code == 2 and "after a paginated command" in err
    code, _, err = _run(cli, "--all", "tickets", "tickets", "list")
    assert code == 2 and "after a paginated command" in err
    code, _, err = _run(cli, "--allow", "tickets", "tickets", "get", "1")
    assert code == 2 and "write --allow-private in full" in err
    code, _, _ = _run(cli, "--allow-private", "--dry-run", "tickets", "tickets", "get", "1")
    assert code == 0
    code, _, _ = _run(cli, "--dry-run", "tickets", "tickets", "get", "1", "--", "--all")
    assert code == 2  # an extra positional, not the switch


# ---------------------------------------------------------------- patch


def test_patch_operations() -> None:
    doc = {"a": {"b": [1, 2]}, "c~/d": 3}
    ops = patch.check(
        [
            {"op": "test", "path": "/c~0~1d", "value": 3},
            {"op": "add", "path": "/a/b/-", "value": 3},
            {"op": "add", "path": "/a/b/0", "value": 0},
            {"op": "remove", "path": "/a/b/1"},
            {"op": "replace", "path": "/c~0~1d", "value": 4},
            {"op": "copy", "from": "/a", "path": "/e"},
            {"op": "move", "from": "/e/b", "path": "/f"},
        ],
        "patch",
    )
    assert patch.apply(doc, ops) == {"a": {"b": [0, 2, 3]}, "c~/d": 4, "e": {}, "f": [0, 2, 3]}
    assert doc == {"a": {"b": [1, 2]}, "c~/d": 3}  # unchanged
    assert patch.apply(doc, patch.check([{"op": "replace", "path": "", "value": 1}], "p")) == 1
    assert patch.apply(doc, patch.check([{"op": "add", "path": "", "value": 2}], "p")) == 2
    same = [
        {"op": "move", "from": "", "path": ""},
        {"op": "test", "path": "/a/b", "value": [1.0, 2]},
    ]
    assert patch.apply(doc, patch.check(same, "p")) == doc


@pytest.mark.parametrize(
    ("op", "message"),
    [
        ({"op": "test", "path": "/a", "value": 2}, "value differs"),
        ({"op": "remove", "path": "/x"}, "'x' is not there"),
        ({"op": "replace", "path": "/x", "value": 1}, "'x' is not there"),
        ({"op": "add", "path": "/l/9", "value": 1}, "out of range"),
        ({"op": "remove", "path": "/l/01"}, "not a list index"),
        ({"op": "remove", "path": "/l/1"}, "out of range"),
        ({"op": "add", "path": "/a/b", "value": 1}, "below a int"),
        ({"op": "add", "path": "/a/b/c", "value": 1}, "below a int"),
        ({"op": "remove", "path": "/a/b"}, "below a int"),
        ({"op": "move", "from": "/m", "path": "/m/n"}, "into itself"),
        ({"op": "remove", "path": ""}, "whole document"),
        ({"op": "test", "path": "/f", "value": 0}, "value differs"),
        ({"op": "test", "path": "/n", "value": [True]}, "value differs"),
        ({"op": "test", "path": "/m", "value": {"x": 1}}, "value differs"),
        ({"op": "test", "path": "/a", "value": "1"}, "value differs"),
        ({"op": "remove", "path": "/l/\u0660"}, "not a list index"),
    ],
)
def test_patch_failures(op: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        patch.apply({"a": 1, "l": [0], "m": {}, "f": False, "n": [1]}, patch.check([op], "p"))


@pytest.mark.parametrize(
    ("ops", "message"),
    [
        ({}, "must be a list"),
        ([{"op": "nope"}], "op must be one of"),
        ([{"op": "add", "path": "/a"}], "add needs path, value"),
        ([{"op": "move", "path": "/a"}], "move needs from, path"),
        ([{"op": "remove", "path": "a"}], "must be a JSON Pointer"),
        ([{"op": "remove", "path": "/a~2"}], "must be a JSON Pointer"),
        ([{"op": [], "path": ""}], "op must be one of"),
    ],
)
def test_patch_shape_errors(ops: Any, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        patch.check(ops, "p")


def test_a_failing_patch_names_its_source(tmp_path: Path) -> None:
    _write(tmp_path)
    data = _data()
    data["sources"][1]["patch"] = [{"op": "remove", "path": "/nope"}]
    with pytest.raises(ConfigError, match=r"sources\[wiki\].patch\[0\]"):
        Pipeline(default_registry()).run(ProjectConfig.from_data(data, base=tmp_path))
    (tmp_path / "one.json").write_text(json.dumps(TICKETS), encoding="utf-8")
    single = {"version": 1, "source": {"type": "openapi", "path": "one.json", "patch": [
        {"op": "remove", "path": "/nope"}
    ]}, "targets": [{"name": "python", "output": "o", "options": {"package": "one"}}]}  # fmt: skip
    with pytest.raises(ConfigError, match=r"source.patch\[0\]"):
        Pipeline(default_registry()).run(ProjectConfig.from_data(single, base=tmp_path))


def test_slim_config_is_checked(tmp_path: Path) -> None:
    from codapact.core.errors import PluginError

    _write(tmp_path)
    data = _data()
    data["cli"]["slim"] = "self"
    result_error = None
    try:
        Pipeline(default_registry()).run(ProjectConfig.from_data(data, base=tmp_path))
    except PluginError as error:
        result_error = error
    assert result_error is not None and "cli.slim" in str(result_error)


def test_a_bad_settings_file_and_double_dash(cli: Any, tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    code, _, err = _run(cli, "--config", str(bad), "--slim", "tickets", "tickets", "get", "1")
    assert code == 2 and "bad.json" in err
    code, out, _ = _run(cli, "--dry-run", "tickets", "tickets", "get", "--", "1")
    assert code == 0 and "/tickets/1" in out


def test_switch_values_are_strict(cli: Any) -> None:
    code, _, err = _run(cli, "--dry-run", "tickets", "tickets", "list", env={"SITE_SLIM": "ture"})
    assert code == 2 and "slim" in err and "true or false" in err
    code, _, _ = _run(cli, "--dry-run", "tickets", "tickets", "list", env={"SITE_SLIM": "OFF"})
    assert code == 0


def test_handlers_without_traits_count_as_writes(cli: Any) -> None:
    import argparse

    args = argparse.Namespace(read_only=True, meta={}, command_words="x")
    with pytest.raises(Exception, match="read-only mode is on"):
        cli.RUNTIME._guard_read_only(args)


def test_schemes_may_not_read_setting_variables(tmp_path: Path) -> None:
    from codapact.model.api import AuthKind, AuthScheme
    from codapact.model.settings import check_setting_variables
    from tests.support import openapi

    api = openapi(TICKETS).api
    assert api is not None
    import dataclasses

    api = dataclasses.replace(api, auth_schemes=(AuthScheme("Read-Only", AuthKind.API_KEY),))
    with pytest.raises(ConfigError, match="<PREFIX>_READ_ONLY"):
        check_setting_variables(api, ("read_only", "slim"), "the generated CLI")


def test_slim_help_escapes_percent_and_empty_config_is_checked(tmp_path: Path) -> None:
    import argparse

    from codapact.runtime.cli import CliRuntime

    parser = argparse.ArgumentParser()
    CliRuntime("acme", "ACME", {}, slim=("discount%",)).add_global_options(parser)
    assert "discount%" in parser.format_help()
    _write(tmp_path)
    data = _data()
    data["cli"]["slim"] = {}
    from codapact.core.errors import PluginError

    with pytest.raises(PluginError, match="cli.slim"):
        Pipeline(default_registry()).run(ProjectConfig.from_data(data, base=tmp_path))


def test_review_two_runtime_fixes(cli: Any) -> None:
    # an option value that names a command is not that command
    code, _, err = _run(cli, "--dry-run", "--extract", "describe", "tickets", "tickets", "get", "1")
    assert "after a paginated command" not in err
    code, _, err = _run(cli, "-o", "json", "--all", "tickets", "tickets", "list")
    assert code == 2 and "after a paginated command" in err
    code, out, err = _run(cli, "-ojson", "--dry-run", "tickets", "tickets", "list")
    assert code == 0 and "GET" in out, err
    code, _, err = _run(cli, "--dry-run", "tickets", "tickets", "list", env={"SITE_READ_ONLY": " "})
    assert code == 2 and "true or false" in err  # blank is not "off", even for a read
    code, _, _ = _run(
        cli, "--dry-run", "tickets", "tickets", "list", env={"SITE_READ_ONLY": "treu"}
    )
    assert code == 2


def test_slim_setting_is_ignored_without_keys(tmp_path: Path) -> None:
    _write(tmp_path)
    data = _data()
    del data["cli"]["default_persona"]
    result = Pipeline(default_registry()).run(ProjectConfig.from_data(data, base=tmp_path))
    assert not result.diagnostics.has_errors
    _, plain = import_generated(tmp_path / "py" / "src", "site_cli")
    code, _, _ = _run(plain, "--dry-run", "tickets", "tickets", "list", env={"SITE_SLIM": "x"})
    assert code == 0


def test_credential_fields_may_not_read_setting_variables() -> None:
    import dataclasses

    from codapact.model.api import AuthKind, AuthScheme
    from codapact.model.settings import check_setting_variables
    from tests.support import openapi

    api = openapi(TICKETS).api
    assert api is not None
    api = dataclasses.replace(api, auth_schemes=(AuthScheme("read", AuthKind.CUSTOM),))
    auth = {"read": {"fields": {"only": {}}}}
    with pytest.raises(ConfigError, match="credential field read.only"):
        check_setting_variables(api, ("read_only",), "the generated CLI", auth)
    check_setting_variables(api, ("read_only",), "the generated CLI", {"read": "x"})


def test_replace_keeps_member_order() -> None:
    doc = {"a": 1, "b": 2, "l": [1, 2]}
    ops = patch.check(
        [
            {"op": "replace", "path": "/a", "value": 3},
            {"op": "replace", "path": "/l/0", "value": 9},
        ],
        "p",
    )
    out = patch.apply(doc, ops)
    assert list(out) == ["a", "b", "l"] and out == {"a": 3, "b": 2, "l": [9, 2]}


def test_empty_switch_values_are_errors(cli: Any, tmp_path: Path) -> None:
    from codapact.model.settings import check_setting_variables
    from tests.support import openapi

    code, _, err = _run(cli, "--dry-run", "tickets", "tickets", "list", env={"SITE_READ_ONLY": ""})
    assert code == 2 and "SITE_READ_ONLY" in err
    settings = tmp_path / "n.json"
    settings.write_text(json.dumps({"read_only": None}), encoding="utf-8")
    code, _, err = _run(cli, "--config", str(settings), "--dry-run", "tickets", "tickets", "list")
    assert code == 2 and "settings file" in err
    api = openapi(TICKETS).api
    assert api is not None
    check_setting_variables(api, ("read_only",), "x", cast(Any, "bad"))


@pytest.mark.parametrize(("slim", "mentioned"), [((), False), (("self",), True)])
def test_start_steps_steer_agents_to_small_outputs(slim: tuple[str, ...], mentioned: bool) -> None:
    from codapact.model.api import Api
    from codapact.runtime.cli import CliRuntime

    steps = " ".join(CliRuntime("acme", "ACME", {}, slim=slim)._start_steps(Api("A", "1", ())))
    assert (
        "--pick KEYS" in steps
        and "pick_keys" in steps
        and "--query" not in steps
        and "--read-only" in steps
    )
    assert ("--slim" in steps) is mentioned


def test_read_only_refuses_builtins_that_change_saved_state(cli: Any) -> None:
    code, _, err = _run(cli, "--read-only", "auth", "logout")
    assert code == 2 and "auth logout changes saved state" in err
    code, _, _ = _run(cli, "--read-only", "auth", "status")  # reading is fine
    assert code == 0
    code, _, err = _run(cli, "--read-only", "--error-format", "json", "auth", "logout")
    assert code == 2 and json.loads(err)["error"]["type"] == "usage"


def test_skill_install_previews_pass_the_read_only_guard() -> None:
    import argparse

    from codapact.core.errors import CodapactError
    from codapact.runtime.cli import CliRuntime

    runtime = CliRuntime("acme", "ACME", {})
    preview = argparse.Namespace(skill_action="install", dry_run=True, read_only=True)
    runtime._guard_saved_state("skill", preview)  # shows what it would write: allowed
    with pytest.raises(CodapactError, match="skill install changes saved state"):
        runtime._guard_saved_state(
            "skill", argparse.Namespace(skill_action="install", read_only=True)
        )
