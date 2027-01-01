"""``sources:``: several contracts merged into one API, and ``cli.personas``."""

from __future__ import annotations

import dataclasses
import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any, cast, override

import pytest

import codapact.pipeline.cli as pipeline_cli
from codapact.commands.derive import derive_commands
from codapact.core.diagnostics import Diagnostics
from codapact.core.errors import ConfigError
from codapact.model.api import Api, AuthKind, AuthScheme, Server
from codapact.model.merge import Part, merge
from codapact.pipeline.config import ProjectConfig
from codapact.pipeline.defaults import default_registry
from codapact.pipeline.pipeline import Pipeline, resolve_personas
from codapact.pipeline.sync import sync
from codapact.pipeline.writer import read_manifest
from codapact.sources.loader import Fetcher, SourceDocument
from codapact.surface.derive import derive_surface
from tests.support import import_generated, openapi

pytestmark = pytest.mark.unit

BASIC = {"basic": {"type": "http", "scheme": "basic"}}


def _get(op: str, tag: str, schema: str | None = None, **extra: Any) -> dict[str, Any]:
    content = (
        {"application/json": {"schema": {"$ref": f"#/components/schemas/{schema}"}}}
        if schema
        else {"application/json": {"schema": {"type": "object"}}}
    )
    return {
        "get": {
            "operationId": op,
            "tags": [tag],
            "responses": {"200": {"description": "ok", "content": content}},
            **extra,
        }
    }


ID = [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}]

TICKETS: dict[str, Any] = {
    "openapi": "3.1.0",
    "info": {"title": "Tickets", "version": "3"},
    "servers": [{"url": "https://example.atlassian.net"}],
    "components": {
        "securitySchemes": BASIC,
        "schemas": {
            "User": {"type": "object", "properties": {"accountId": {"type": "string"}}},
            "Ticket": {"type": "object", "properties": {"key": {"type": "string"}}},
        },
    },
    "security": [{"basic": []}],
    "paths": {
        "/tickets": _get("listTickets", "Tickets", "Ticket"),
        "/tickets/{id}": {
            **_get("getTicket", "Tickets", "Ticket", parameters=ID),
            "delete": {
                "operationId": "deleteTicket",
                "tags": ["Tickets"],
                "parameters": ID,
                "responses": {"204": {"description": "gone"}},
            },
        },
        "/myself": _get("getCurrentUser", "Myself", "User"),
    },
}

WIKI: dict[str, Any] = {
    "openapi": "3.1.0",
    "info": {"title": "Wiki", "version": "2"},
    "servers": [{"url": "https://example.atlassian.net/wiki"}],
    "components": {
        "securitySchemes": BASIC,
        "schemas": {
            "User": {"type": "object", "properties": {"email": {"type": "string"}}},
        },
    },
    "security": [{"basic": []}],
    "paths": {
        "/pages/{id}": _get("getPage", "Pages", parameters=ID),
        "/user/current": _get("getCurrentUser", "Users", "User"),
    },
}

PERSONAS = {
    "tickets": {
        "description": "Ticket work",
        "include": [{"namespace": "tickets.*"}],
        "exclude": [{"namespace": "tickets.tickets", "read_only": False}],
    },
    "wiki": {"description": "Pages", "include": [{"namespace": "wiki.*"}]},
}


def _write(tmp_path: Path) -> None:
    (tmp_path / "tickets.json").write_text(json.dumps(TICKETS), encoding="utf-8")
    (tmp_path / "wiki.json").write_text(json.dumps(WIKI), encoding="utf-8")


def _data(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "version": 1,
        "api": {"name": "Site"},
        "sources": [
            {
                "name": "tickets",
                "type": "openapi",
                "path": "tickets.json",
                "upstream": "https://example.com/tickets.json",
                "shape": [{"group": {"by": "tag"}}],
            },
            {
                "name": "wiki",
                "type": "openapi",
                "path": "wiki.json",
                "upstream": "https://example.com/wiki.json",
                "shape": [
                    {"server": {"url": "https://example.atlassian.net", "prefix": "/wiki"}},
                    {"group": {"by": "tag"}},
                ],
            },
        ],
        "cli": {"program": "site", "personas": PERSONAS, "default_persona": "tickets"},
        "readme": {"name": "Site", "docs": "https://example.com/docs"},
        "targets": [
            {"name": "python", "output": "py", "options": {"package": "site_cli"}},
            {"name": "python-cli", "output": "py"},
            {"name": "python-readme", "output": "."},
        ],
    }
    data.update(overrides)
    return data


@pytest.fixture
def generated(tmp_path: Path) -> tuple[Path, Any]:
    _write(tmp_path)
    config = ProjectConfig.from_data(_data(), base=tmp_path)
    result = Pipeline(default_registry()).run(config)
    assert not result.diagnostics.has_errors, [str(d) for d in result.diagnostics]
    _, cli = import_generated(tmp_path / "py" / "src", "site_cli")
    return tmp_path, cli


def _run(cli: Any, *argv: str, env: dict[str, str] | None = None) -> tuple[int, str, str]:
    runtime = dataclasses.replace(
        cli.RUNTIME, environ={"XDG_CONFIG_HOME": "/nonexistent-codapact", **(env or {})}
    )
    cli.RUNTIME = runtime  # build_parser reads the module's RUNTIME
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = runtime.main(
                cli.build_parser, lambda o: cli.Client(**o), cli._api_model, list(argv),
                stdout=out, stderr=err,
            )  # fmt: skip
        except SystemExit as exit_:  # --help
            code = int(exit_.code or 0)
    return code, out.getvalue(), err.getvalue()


# ---------------------------------------------------------------- merge


def test_merged_model_namespaces_prefixes_and_renames(generated: tuple[Path, Any]) -> None:
    root, cli = generated
    api = cli._api_model()
    names = {op.name: op.namespace for op in api.operations}
    assert names["tickets_get_current_user"] == ("tickets", "myself")
    assert names["wiki_get_current_user"] == ("wiki", "users")
    assert names["get_ticket"] == ("tickets", "tickets")
    assert {"TicketsUser", "WikiUser", "Ticket"} <= {t.name for t in api.types}
    assert api.name == "Site" and api.version == "tickets 3; wiki 2"
    assert [s.url for s in api.servers] == ["https://example.atlassian.net"]
    assert [s.name for s in api.auth_schemes] == ["basic"]
    manifest = read_manifest(root / "py") or {}
    listed = manifest["source"]["sources"]
    assert [s["name"] for s in listed] == ["tickets", "wiki"]
    assert len(manifest["source"]["sha256"]) == 64
    readme = (root / "README.md").read_text(encoding="utf-8")
    assert "Contract `tickets`" in readme and "Contract `wiki`" in readme
    assert "pinned copy of <https://example.com/wiki.json>, SHA-256" in readme


def test_commands_drop_the_source_prefix(generated: tuple[Path, Any]) -> None:
    _, cli = generated
    code, out, err = _run(
        cli, "--persona", "all", "--base-url", "https://example.atlassian.net", "--dry-run",
        "wiki", "users", "get",
    )  # fmt: skip
    assert code == 0, err
    assert json.loads(out)["url"] == "https://example.atlassian.net/wiki/user/current"


def test_merge_rules() -> None:
    diagnostics = Diagnostics()
    one = openapi(TICKETS).api
    other = openapi(WIKI).api
    assert one is not None and other is not None
    other = dataclasses.replace(other, servers=(Server("https://elsewhere.example"),))
    merged = merge(
        [Part("a", one), Part("b", other, ("b",))],
        diagnostics,
        version="9",
        docs="Both",
    )
    assert merged.version == "9" and merged.docs == "Both" and merged.name == "Tickets"
    assert {op.namespace for op in merged.operations if op.name == "get_ticket"} == {()}
    assert [d.code for d in diagnostics] == ["merge.servers"]

    conflicting = dataclasses.replace(other, auth_schemes=(AuthScheme("basic", AuthKind.BEARER),))
    diagnostics = Diagnostics()
    merge([Part("a", one), Part("b", conflicting)], diagnostics)
    assert [d.code for d in diagnostics if d.code.startswith("merge.auth")] == ["merge.auth"]
    with pytest.raises(ValueError, match="at least one"):
        merge([], Diagnostics())


def test_a_source_that_fails_stops_the_merge(tmp_path: Path) -> None:
    _write(tmp_path)
    unsupported = {"get": {"responses": {"200": {"content": {"none": {}}}}}}
    (tmp_path / "wiki.json").write_text(
        json.dumps({**WIKI, "paths": {"/x": unsupported}}), encoding="utf-8"
    )
    data = _data()
    data["sources"][1]["shape"] = []
    result = Pipeline(default_registry()).run(ProjectConfig.from_data(data, base=tmp_path))
    assert result.api is None or result.diagnostics.has_errors


def test_merged_model_errors_stop_generation(tmp_path: Path) -> None:
    _write(tmp_path)
    data = _data()
    data["sources"][1]["shape"] = [{"group": {"by": "tag"}}]  # same namespaces, other server
    data["sources"][1]["namespace"] = ""
    data["sources"][0]["namespace"] = ""
    data["cli"] = {"program": "site"}
    result = Pipeline(default_registry()).run(ProjectConfig.from_data(data, base=tmp_path))
    assert "merge.servers" in {d.code for d in result.diagnostics}


def test_a_selection_in_one_source_names_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from codapact.pipeline import pipeline as pipeline_module

    real = pipeline_module.validate
    calls = {"n": 0}

    def flaky(api: Api) -> Diagnostics:  # the first source's first check finds an error
        calls["n"] += 1
        found = real(api)
        if calls["n"] == 1:
            found.error("model.duplicate", "an error in a dropped operation")
        return found

    monkeypatch.setattr(pipeline_module, "validate", flaky)
    _write(tmp_path)
    data = _data()
    data["sources"][0]["shape"] = [
        {"select": {"exclude": ["get_ticket"]}},
        {"group": {"by": "tag"}},
    ]
    result = Pipeline(default_registry()).run(
        ProjectConfig.from_data(data, base=tmp_path), dry_run=True
    )
    messages = [d.message for d in result.diagnostics if d.code == "model.outside-selection"]
    assert len(messages) == 1 and "in source 'tickets'" in messages[0]


def test_one_source_reports_its_shape_without_a_source_name(tmp_path: Path) -> None:
    (tmp_path / "tickets.json").write_text(json.dumps(TICKETS), encoding="utf-8")
    config = ProjectConfig.from_data(
        {
            "version": 1,
            "source": {"type": "openapi", "path": "tickets.json"},
            "shape": [{"group": {"by": "tag"}}],
            "targets": [{"name": "python", "output": "py", "options": {"package": "t"}}],
        },
        base=tmp_path,
    )
    result = Pipeline(default_registry()).run(config, dry_run=True)
    assert result.shape_report and "source" not in result.shape_report[0]
    assert not config.merged and config.sources == (config.source,)


# ---------------------------------------------------------------- config


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"source": {"type": "openapi", "path": "x"}}, "exactly one of 'source'"),
        ({"sources": []}, "non-empty list"),
        ({"api": {"title": "x"}}, "api takes name"),
    ],
)
def test_sources_config_errors(change: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        ProjectConfig.from_data(_data(**change), base=Path())


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("name", "Tickets", "lower kebab case"),
        ("namespace", 3, "namespace must be a string"),
        ("shape", {}, "shape must be a list"),
        ("bogus", 1, "unknown keys"),
    ],
)
def test_source_entry_errors(key: str, value: Any, message: str) -> None:
    data = _data()
    data["sources"][0][key] = value
    with pytest.raises(ConfigError, match=message):
        ProjectConfig.from_data(data, base=Path())


def test_source_names_are_distinct_and_api_needs_sources() -> None:
    data = _data()
    data["sources"][1]["name"] = "tickets"
    with pytest.raises(ConfigError, match="distinct name"):
        ProjectConfig.from_data(data, base=Path())
    single = {k: v for k, v in _data().items() if k != "sources"}
    single["source"] = {"type": "openapi", "path": "x"}
    with pytest.raises(ConfigError, match="only applies with 'sources'"):
        ProjectConfig.from_data(single, base=Path())
    single.pop("api")
    single["source"]["name"] = "x"
    with pytest.raises(ConfigError, match="unknown keys"):
        ProjectConfig.from_data(single, base=Path())


def test_dotted_namespace() -> None:
    data = _data()
    data["sources"][1]["namespace"] = "docs.wiki"
    config = ProjectConfig.from_data(data, base=Path())
    assert config.sources[1].namespace == ("docs", "wiki")
    assert config.merged


# ---------------------------------------------------------------- sync


class _Fetcher(Fetcher):
    def __init__(self, remote: dict[str, bytes]) -> None:
        super().__init__()
        self.remote = remote

    @override
    def fetch(self, location: str, **kwargs: Any) -> SourceDocument:
        if location in self.remote:
            return SourceDocument(location, self.remote[location])
        return super().fetch(location, **kwargs)


def test_sync_checks_each_source(project_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = project_file.parent
    config = ProjectConfig.from_data(_data(), base=root)
    changed = json.dumps({**WIKI, "info": {"title": "Wiki", "version": "3"}}).encode()
    fetcher = _Fetcher(
        {
            "https://example.com/tickets.json": (root / "tickets.json").read_bytes(),
            "https://example.com/wiki.json": changed,
        }
    )
    current = sync(config, write=False, fetcher=fetcher, source=config.sources[0])
    assert current.describe().startswith("up to date") and not current.behind
    stale = sync(config, write=True, fetcher=fetcher, source=config.sources[1])
    assert stale.written and stale.behind == (root / "py", root)

    monkeypatch.setattr(
        pipeline_cli, "sync", lambda config, **kw: sync(config, fetcher=fetcher, **kw)
    )
    out = io.StringIO()
    code = pipeline_cli.main(["sync", "--check", "-c", str(root / "codapact.yaml")], out=out)
    assert code == 3
    lines = out.getvalue().splitlines()
    assert lines[0].startswith("tickets: up to date") and lines[1].startswith("wiki: ")


@pytest.fixture
def project_file(generated: tuple[Path, Any]) -> Path:
    import yaml

    root, _ = generated
    path = root / "codapact.yaml"
    path.write_text(yaml.safe_dump(_data()), encoding="utf-8")
    return path


def test_sync_command_on_sources(project_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = project_file.parent
    fetcher = _Fetcher(
        {
            "https://example.com/tickets.json": json.dumps({**TICKETS, "x": 1}).encode(),
            "https://example.com/wiki.json": (root / "wiki.json").read_bytes(),
        }
    )
    monkeypatch.setattr(
        pipeline_cli, "sync", lambda config, **kw: sync(config, fetcher=fetcher, **kw)
    )
    out, err = io.StringIO(), io.StringIO()
    assert pipeline_cli.main(["sync", "--check", "-c", str(project_file)], out=out, err=err) == 3
    assert out.getvalue().startswith("tickets: out of date")
    out = io.StringIO()
    assert pipeline_cli.main(["sync", "-c", str(project_file)], out=out, err=err) == 0
    assert "tickets: updated" in out.getvalue() and "regenerate" in out.getvalue()
    err = io.StringIO()
    code = pipeline_cli.main(
        ["sync", "--from", "https://x.example", "-c", str(project_file)], err=err
    )
    assert code == 1 and "--from needs a project with one source" in err.getvalue()

    import yaml

    data = _data()
    for source in data["sources"]:
        source.pop("upstream")
    project_file.write_text(yaml.safe_dump(data), encoding="utf-8")
    err = io.StringIO()
    assert pipeline_cli.main(["sync", "-c", str(project_file)], err=err) == 1
    assert "set sources[].upstream" in err.getvalue()


# ---------------------------------------------------------------- personas: generation


def test_personas_resolve_to_operations() -> None:
    api = openapi(TICKETS).api
    assert api is not None
    resolved, default = resolve_personas(
        {"personas": {"t": {"description": " Ticket\n work ", "include": ["*ticket*"]}}}, api
    )
    assert resolved == {
        "t": {
            "description": "Ticket work",
            "operations": ["delete_ticket", "get_ticket", "list_tickets"],
        }
    }
    assert default == ""
    assert resolve_personas({}, api) == ({}, "")


@pytest.mark.parametrize(
    ("cli", "message"),
    [
        ({"default_persona": "x"}, "needs cli.personas"),
        ({"personas": []}, "must map persona names"),
        ({"personas": {"Bad": {}}}, "lower kebab case"),
        ({"personas": {"all": {}}}, "reserved"),
        ({"personas": {"x": {"other": 1}}}, "takes description"),
        ({"personas": {"x": {"description": " "}}}, "non-empty string"),
        ({"personas": {"x": {"description": "d"}}}, "at least one selector"),
        ({"personas": {"x": {"description": "d", "include": ["nope"]}}}, "matches no operation"),
        (
            {"personas": {"x": {"description": "d", "include": ["*"], "exclude": ["*"]}}},
            "shows no operation",
        ),
        (
            {"personas": {"x": {"description": "d", "include": ["*"]}}, "default_persona": "y"},
            "is not a persona",
        ),
    ],
)
def test_persona_config_errors(cli: dict[str, Any], message: str) -> None:
    api = openapi(TICKETS).api
    assert api is not None
    with pytest.raises(ConfigError, match=message):
        resolve_personas(cli, api)


def test_cli_target_checks_resolved_personas() -> None:
    from codapact.core.errors import PluginError
    from codapact.plugins.protocol import GenerationRequest
    from codapact.targets.python.cli import _personas

    api = openapi(TICKETS).api
    assert api is not None
    request = GenerationRequest(
        api=api, surface=cast(Any, None), commands=None, options={"personas": {"x": 1}}
    )
    with pytest.raises(PluginError, match="personas must map"):
        _personas(request)


# ---------------------------------------------------------------- personas: runtime


def test_default_persona_hides_other_commands(generated: tuple[Path, Any]) -> None:
    _, cli = generated
    code, out, _ = _run(cli, "--help")
    assert code == 0
    assert "persona: tickets (3 of 6 commands shown)" in out
    assert "\n    wiki " not in out and "\n    tickets " in out and "personas" in out
    code, out, _ = _run(cli, "tickets", "--help")
    assert "    tickets   get, list\n" in out  # delete is hidden: the title is rebuilt

    _, out, _ = _run(cli, "__complete", "")
    assert "wiki" not in out.split() and "tickets" in out.split()
    _, out, _ = _run(cli, "describe", "--brief")
    described = json.loads(out)
    assert {c["command"] for c in described["commands"]} == {
        "tickets myself get-current-user",
        "tickets tickets get",
        "tickets tickets list",
    }
    assert described["personas"]["active"] == ["tickets"]
    assert described["personas"]["chosen_by"] == "default"
    assert any("--persona NAME" in step for step in described["start"])
    assert "SITE_PERSONA" in json.loads(_run(cli, "describe")[1])["environment"]


def test_hidden_commands_still_run_and_describe(generated: tuple[Path, Any]) -> None:
    _, cli = generated
    base = ("--base-url", "https://example.atlassian.net", "--dry-run")
    code, out, err = _run(cli, *base, "wiki", "pages", "get", "1")
    assert code == 0, err
    assert json.loads(out)["url"].endswith("/wiki/pages/1")
    code, out, _ = _run(cli, "describe", "wiki", "pages", "get")
    assert code == 0 and json.loads(out)["command"] == "wiki pages get"
    code, out, _ = _run(cli, "describe", "tickets", "--brief")
    assert {c["command"] for c in json.loads(out)} == {
        "tickets myself get-current-user",
        "tickets tickets get",
        "tickets tickets list",
    }


def test_persona_precedence(generated: tuple[Path, Any], tmp_path: Path) -> None:
    _, cli = generated
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"persona": "wiki"}), encoding="utf-8")

    def active(*argv: str, env: dict[str, str] | None = None) -> tuple[list[str], str]:
        _, out, _ = _run(cli, *argv, "personas", env=env)
        data = json.loads(out)
        return data["active"], data["chosen_by"]

    assert active() == (["tickets"], "default")
    assert active("--config", str(settings)) == (["wiki"], "settings file")
    env = {"SITE_PERSONA": "tickets,wiki"}
    assert active("--config", str(settings), env=env) == (["tickets", "wiki"], "SITE_PERSONA")
    assert active("--persona", "all", env=env) == (["all"], "--persona")
    code, out, _ = _run(cli, "--persona", "all", "--help")
    assert "persona:" not in out and "\n    wiki " in out
    code, _, err = _run(cli, "--persona", "nope", "personas")
    assert code == 2 and "unknown persona nope (from --persona)" in err
    code, _, err = _run(cli, "--error-format", "json", "--persona", "nope", "personas")
    assert code == 2 and json.loads(err)["error"]["type"] == "usage"

    runtime = dataclasses.replace(cli.RUNTIME, environ={}, default_persona="")
    assert runtime.active_personas([]) == (["all"], "default")
    runtime = dataclasses.replace(runtime, default_persona=",")
    assert runtime.active_personas(["--config", "/nonexistent/x.json"]) == (["all"], "default")


def test_personas_table(generated: tuple[Path, Any]) -> None:
    _, cli = generated
    code, out, _ = _run(cli, "personas", "-o", "table")
    assert code == 0
    assert out.splitlines()[0].split() == ["NAME", "DESCRIPTION", "COMMANDS", "ACTIVE"]
    assert "active: tickets" in out


def test_a_cli_without_personas(tmp_path: Path) -> None:
    from codapact.runtime.cli import CliRuntime

    runtime = CliRuntime(program="x", env_prefix="X", environ={})
    assert runtime.active_personas() == (["all"], "none defined")


# ---------------------------------------------------------------- contract quirks


def test_lenient_mode_renames_a_reused_operation_id() -> None:
    doc = json.loads(json.dumps(TICKETS))
    doc["paths"]["/tickets/mine"] = _get("listTickets", "Tickets", "Ticket")
    lenient = openapi(doc, strict=False)
    assert lenient.api is not None
    assert "get_tickets_mine" in {op.name for op in lenient.api.operations}
    assert "openapi.duplicate-name" in {d.code for d in lenient.diagnostics}
    strict = openapi(doc)
    assert strict.api is None
    assert any("duplicate operation name" in d.message for d in strict.diagnostics)


def test_any_media_type_responses() -> None:
    doc = json.loads(json.dumps(TICKETS))
    doc["paths"]["/tickets"]["get"]["responses"]["200"]["content"] = {
        "*/*": {"schema": {"$ref": "#/components/schemas/Ticket"}}
    }
    doc["paths"]["/myself"]["get"]["responses"]["200"]["content"] = {"*/*": {}}
    api = openapi(doc).api
    assert api is not None
    from codapact.model.api import HttpBinding

    media = {
        op.name: next(r.media_type for r in b.responses if r.status == "200")
        for op in api.operations
        if (b := op.binding(HttpBinding)) is not None and op.name != "delete_ticket"
    }
    assert media["list_tickets"] == "application/json"
    assert media["get_current_user"] == "application/octet-stream"


def test_a_merge_that_breaks_the_model_stops(tmp_path: Path) -> None:
    _write(tmp_path)
    doc = json.loads(json.dumps(TICKETS))
    doc["paths"]["/x"] = _get("ticketsGetCurrentUser", "Myself", "User")  # the merged name
    (tmp_path / "tickets.json").write_text(json.dumps(doc), encoding="utf-8")
    data = _data()
    data["cli"] = {"program": "site"}
    result = Pipeline(default_registry()).run(ProjectConfig.from_data(data, base=tmp_path))
    assert result.api is None and result.diagnostics.has_errors


def test_persona_helpers_on_plain_parsers() -> None:
    import argparse

    from codapact.runtime import cli_tools

    assert cli_tools.apply_persona(argparse.ArgumentParser(), set()) == (0, 0)
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers()
    for name in "abcdef":
        commands.add_parser(name, help=name).set_defaults(handler=print, meta={"operation": name})
    assert cli_tools.apply_persona(parser, set("abcde")) == (5, 6)
    assert cli_tools.group_title(commands) == "a, b, c, … (5 commands)"
    assert cli_tools.hidden_names(commands) == {"f"}


# ---------------------------------------------------------------- review follow-ups


def test_single_source_nested_names_are_unchanged() -> None:
    from codapact.surface.derive import SurfaceOptions, derive_surface

    api = openapi(TICKETS).api
    assert api is not None
    api = dataclasses.replace(
        api,
        operations=tuple(
            dataclasses.replace(op, namespace=("tickets", "admin")) for op in api.operations
        ),
    )
    surface = derive_surface(api, SurfaceOptions(), Diagnostics())
    names = {m.name.snake for m in surface.root.children[0].children[0].methods}
    assert "get_current_user" in names  # a leading "tickets" word would not be dropped either


def test_persona_flag_is_reserved_and_scheme_names_checked(tmp_path: Path) -> None:
    _write(tmp_path)
    doc = json.loads(json.dumps(TICKETS))
    doc["paths"]["/tickets"]["get"]["parameters"] = [
        {"name": "persona", "in": "query", "schema": {"type": "string"}}
    ]
    (tmp_path / "tickets.json").write_text(json.dumps(doc), encoding="utf-8")
    result = Pipeline(default_registry()).run(
        ProjectConfig.from_data(_data(), base=tmp_path), dry_run=True
    )
    assert not result.diagnostics.has_errors
    assert result.commands is not None
    flags = {
        a.flag.kebab
        for g in result.commands.root.groups
        for sub in g.groups
        for c in sub.commands
        for a in c.args
    }
    assert "arg-persona" in flags and "persona" not in flags

    api = openapi(TICKETS).api
    assert api is not None
    api = dataclasses.replace(api, auth_schemes=(AuthScheme("persona", AuthKind.BEARER),))
    with pytest.raises(ConfigError, match="reads <PREFIX>_PERSONA"):
        resolve_personas({"personas": PERSONAS}, api)
    with pytest.raises(ConfigError, match="cli.personas.x"):
        resolve_personas(
            {"personas": {"x": {"description": "d", "include": [{"kind": "write"}]}}},
            dataclasses.replace(api, auth_schemes=()),
        )


def test_persona_values_from_the_environment_are_not_echoed(generated: tuple[Path, Any]) -> None:
    _, cli = generated
    code, _, err = _run(cli, "personas", env={"SITE_PERSONA": "s3cret"})
    assert code == 2 and "s3cret" not in err and "SITE_PERSONA" in err
    _, out, _ = _run(cli, "--pers", "wiki", "personas")
    assert json.loads(out)["active"] == ["wiki"]
    _, out, _ = _run(cli, "--persona=wiki", "personas")
    assert json.loads(out)["active"] == ["wiki"]


def test_hidden_groups_and_examples(generated: tuple[Path, Any]) -> None:
    from codapact.runtime import cli_tools

    _, cli = generated
    code, _, err = _run(cli, "describe", "wiki", "--brief")
    assert code == 2 and "no command matches" in err
    runtime = dataclasses.replace(cli.RUNTIME, environ={})
    parser = cli.build_parser()
    parser.epilog = "examples:\n  site wiki pages get 1\n  site tickets tickets list\n"
    runtime._apply_persona(parser, [])
    assert (
        "site wiki pages get" not in parser.epilog and "site tickets tickets list" in parser.epilog
    )
    assert not cli_tools.is_hidden(parser, ["nope"])
    assert not cli_tools.is_hidden(parser, ["tickets", "tickets", "list", "extra"])


def test_merge_compares_urls_and_custom_scheme_identity() -> None:
    one = openapi(TICKETS).api
    assert one is not None
    described = dataclasses.replace(
        one, servers=(Server("https://example.atlassian.net", "Production"),)
    )
    diagnostics = Diagnostics()
    merge([Part("a", one), Part("b", described)], diagnostics)
    assert "merge.servers" not in {d.code for d in diagnostics}
    digest = dataclasses.replace(
        one, auth_schemes=(AuthScheme("x", AuthKind.CUSTOM, docs="digest"),)
    )
    mtls = dataclasses.replace(one, auth_schemes=(AuthScheme("x", AuthKind.CUSTOM, docs="mtls"),))
    diagnostics = Diagnostics()
    merge([Part("a", digest), Part("b", mtls)], diagnostics)
    assert "merge.auth" in {d.code for d in diagnostics}


def test_normalized_names_and_shared_files() -> None:
    data = _data()
    data["sources"][0]["name"] = "v2"
    data["sources"][1]["name"] = "v-2"
    with pytest.raises(ConfigError, match="v2 and v-2 count as one"):
        ProjectConfig.from_data(data, base=Path())
    data = _data()
    data["sources"][1]["path"] = "tickets.json"
    with pytest.raises(ConfigError, match="listed twice with different upstreams"):
        ProjectConfig.from_data(data, base=Path())


def test_sync_sees_a_source_the_output_lacks(project_file: Path) -> None:
    from codapact.pipeline.sync import _generated_from

    root = project_file.parent
    assert _generated_from(root / "py", "nope") == ""
    assert _generated_from(root / "missing", "tickets") is None
    (root / "plain").mkdir()
    (root / "plain" / ".codapact-manifest.json").write_text(
        json.dumps({"source": {"sha256": "x"}}), encoding="utf-8"
    )
    assert _generated_from(root / "plain", "tickets") == ""


def test_one_named_source_takes_from(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import yaml

    _write(tmp_path)
    data = _data()
    data["sources"] = data["sources"][:1]
    data["cli"] = {"program": "site"}
    (tmp_path / "codapact.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    fetcher = _Fetcher({"https://other.example/t.json": (tmp_path / "tickets.json").read_bytes()})
    monkeypatch.setattr(
        pipeline_cli, "sync", lambda config, **kw: sync(config, fetcher=fetcher, **kw)
    )
    out = io.StringIO()
    argv = ["sync", "--check", "--from", "https://other.example/t.json"]
    assert pipeline_cli.main([*argv, "-c", str(tmp_path / "codapact.yaml")], out=out) == 0
    assert out.getvalue().startswith("tickets: up to date")


def test_duplicate_fallback_names_get_a_suffix() -> None:
    doc = json.loads(json.dumps(TICKETS))
    doc["paths"]["/foo"] = _get("getBar", "Tickets")
    doc["paths"]["/bar"] = _get("getBar", "Tickets")
    api = openapi(doc, strict=False).api
    assert api is not None
    assert {"get_bar", "get_bar_2"} <= {op.name for op in api.operations}


def test_any_media_type_text_response() -> None:
    from codapact.model.api import HttpBinding

    doc = json.loads(json.dumps(TICKETS))
    doc["paths"]["/myself"]["get"]["responses"]["200"]["content"] = {
        "*/*": {"schema": {"type": "string"}}
    }
    api = openapi(doc).api
    assert api is not None
    binding = api.operation("get_current_user").binding(HttpBinding)
    assert binding is not None
    assert binding.responses[0].media_type == "text/plain"


def test_readme_badge_uses_a_contract_upstream(tmp_path: Path) -> None:
    _write(tmp_path)
    data = _data()
    data["readme"] = {"name": "Site", "badges": ["api"], "repository": "acme/site"}
    data["sources"][0].pop("upstream")
    result = Pipeline(default_registry()).run(ProjectConfig.from_data(data, base=tmp_path))
    assert not result.diagnostics.has_errors
    readme = (tmp_path / "README.md").read_text(encoding="utf-8")
    assert "(https://example.com/wiki.json)" in readme and "sync --check" in readme


# ---------------------------------------------------------------- review pass 2


def test_aliased_paths_with_different_upstreams_conflict() -> None:
    data = _data()
    data["sources"][1]["path"] = "./tickets.json"
    with pytest.raises(ConfigError, match="listed twice with different upstreams"):
        ProjectConfig.from_data(data, base=Path())


def test_a_bad_namespace_is_a_config_error() -> None:
    data = _data()
    data["sources"][1]["namespace"] = "docs.---"
    with pytest.raises(ConfigError, match=r"sources\[1\].namespace"):
        ProjectConfig.from_data(data, base=Path())


def test_persona_env_is_masked_without_personas(generated: tuple[Path, Any]) -> None:
    _, cli = generated
    plain = dataclasses.replace(cli.RUNTIME, personas={}, environ={"SITE_PERSONA": "k"})
    assert "k" in plain._secrets()
    assert "k" not in dataclasses.replace(plain, personas=cli.RUNTIME.personas)._secrets()


def test_replacement_flags_never_collide(tmp_path: Path) -> None:
    _write(tmp_path)
    doc = json.loads(json.dumps(TICKETS))
    doc["paths"]["/tickets"]["get"]["parameters"] = [
        {"name": name, "in": "query", "schema": {"type": "string"}}
        for name in ("arg_persona", "persona")
    ]
    (tmp_path / "tickets.json").write_text(json.dumps(doc), encoding="utf-8")
    result = Pipeline(default_registry()).run(
        ProjectConfig.from_data(_data(), base=tmp_path), dry_run=True
    )
    assert result.commands is not None
    listed = next(
        c
        for g in result.commands.root.groups
        for sub in g.groups
        for c in sub.commands
        if c.operation == "list_tickets"
    )
    flags = [a.flag.kebab for a in listed.args]
    assert len(flags) == len(set(flags)) and "arg-arg-persona" in flags


def test_fallback_names_never_take_an_explicit_id() -> None:
    doc = json.loads(json.dumps(TICKETS))
    doc["paths"] = {
        "/one": _get("listA", "T"),
        "/two": _get("listA", "T"),
        "/three": _get("getTwo", "T"),
    }
    api = openapi(doc, strict=False).api
    assert api is not None
    from codapact.model.api import HttpBinding

    paths = {op.name: op.binding(HttpBinding).path for op in api.operations}  # type: ignore[union-attr]
    assert paths["get_two"] == "/three" and paths["get_two_2"] == "/two"


def test_persona_flag_is_read_like_argparse(generated: tuple[Path, Any]) -> None:
    import argparse

    from codapact.runtime import cli_tools

    _, cli = generated
    for flag in ("--pe", "--per"):
        _, out, _ = _run(cli, flag, "wiki", "personas")
        assert json.loads(out)["active"] == ["wiki"]
    parser = argparse.ArgumentParser()
    parser.add_argument("--persona")
    parser.add_argument("--verbose", action="store_true")
    command = parser.add_subparsers().add_parser("run")
    command.add_argument("--person")
    assert cli_tools.option_value(parser, ["run", "--person", "x"], "--persona") is None
    assert cli_tools.option_value(parser, ["--verbose", "--pe=a", "run"], "--persona") == "a"
    assert (
        cli_tools.option_value(parser, ["--nope", "x", "--", "--persona", "b"], "--persona") is None
    )
    assert cli_tools.option_value(parser, ["--persona"], "--persona") == ""


def test_scheme_named_like_the_persona_variable() -> None:
    api = openapi(TICKETS).api
    assert api is not None
    api = dataclasses.replace(api, auth_schemes=(AuthScheme("PerSona", AuthKind.BEARER),))
    with pytest.raises(ConfigError, match="reads <PREFIX>_PERSONA"):
        resolve_personas({"personas": PERSONAS}, api)


def test_text_binding_decodes_a_json_string() -> None:
    from codapact.core.net import HttpResponse
    from codapact.model.api import HttpResponse as Bound
    from codapact.runtime.protocols.http import HttpAdapter

    adapter = HttpAdapter.__new__(HttpAdapter)
    bound = Bound("200", "result", "text/plain")

    def payload(body: bytes, kind: str) -> Any:
        response = HttpResponse(200, {"Content-Type": kind}, body)
        return adapter._payload(cast(Any, None), response, bound, None, "")

    assert payload(b'"ready"', "application/json") == "ready"
    assert payload(b"[1]", "application/json") == "[1]"
    assert payload(b"ready", "application/json") == "ready"
    assert payload(b'"ready"', "text/plain") == '"ready"'


def test_sync_sees_reordered_or_removed_sources(project_file: Path) -> None:
    from codapact.pipeline.sync import _generated_from

    root = project_file.parent / "py"
    digest = _generated_from(root, "tickets", ("tickets", "wiki"))
    assert digest
    assert _generated_from(root, "tickets", ("wiki", "tickets")) == ""
    assert _generated_from(root, "tickets", ("tickets",)) == ""


def test_shared_namespace_keeps_merged_names() -> None:
    from codapact.surface.derive import SurfaceOptions, derive_surface

    one, two = openapi(TICKETS).api, openapi(WIKI).api
    assert one is not None and two is not None
    api = merge([Part("a", one), Part("b", two)], Diagnostics())
    surface = derive_surface(api, SurfaceOptions(), Diagnostics())
    names = {m.name.snake for m in surface.root.methods}
    assert {"a_get_current_user", "b_get_current_user"} <= names


def test_renamed_merged_operations_take_their_new_names() -> None:
    from codapact.shaping.transforms import Rename
    from codapact.surface.derive import SurfaceOptions, derive_surface

    one, two = openapi(TICKETS).api, openapi(WIKI).api
    assert one is not None and two is not None
    api = merge([Part("a", one, ("a",)), Part("b", two, ("b",))], Diagnostics())
    renames = {"operations": {"a_get_current_user": "fetch", "list_tickets": "a_get_current_user"}}
    api = Rename().apply(api, renames, Diagnostics()).api
    surface = derive_surface(api, SurfaceOptions(trim_namespace=False), Diagnostics())
    tickets = next(n for n in surface.root.children if n.name is not None and n.name.snake == "a")
    assert {"fetch", "a_get_current_user"} <= {m.name.snake for m in tickets.methods}
    wiki = next(n for n in surface.root.children if n.name is not None and n.name.snake == "b")
    assert "get_current_user" in {m.name.snake for m in wiki.methods}


def test_merge_ignores_scope_order_and_warns_on_serverless_parts() -> None:
    from codapact.model.api import OAuthFlow, OAuthFlowKind

    one = openapi(TICKETS).api
    assert one is not None

    def oauth(*scopes: str) -> Api:
        flows = (
            OAuthFlow(OAuthFlowKind.DEVICE_CODE, token_url="https://t", scopes=scopes),
            OAuthFlow(OAuthFlowKind.CLIENT_CREDENTIALS, token_url="https://t"),
        )
        if scopes[0] == "write":
            flows = flows[::-1]
        return dataclasses.replace(
            one, auth_schemes=(AuthScheme("o", AuthKind.OAUTH2, flows=flows),)
        )

    diagnostics = Diagnostics()
    merge([Part("a", oauth("read", "write")), Part("b", oauth("write", "read"))], diagnostics)
    assert "merge.auth" not in {d.code for d in diagnostics}

    based = dataclasses.replace(one, servers=(Server("https://site.example/core"),))
    diagnostics = Diagnostics()
    merge([Part("a", based), Part("b", dataclasses.replace(one, servers=()))], diagnostics)
    assert "declares no server" in " ".join(d.message for d in diagnostics)


# ---------------------------------------------------------------- review pass 3


def test_absolute_and_relative_paths_to_one_file_conflict(tmp_path: Path) -> None:
    data = _data()
    data["sources"][1]["path"] = str(tmp_path / "tickets.json")
    with pytest.raises(ConfigError, match="listed twice with different upstreams"):
        ProjectConfig.from_data(data, base=tmp_path)


def test_derived_names_never_take_an_explicit_id() -> None:
    from codapact.model.api import HttpBinding

    doc = json.loads(json.dumps(TICKETS))
    pets = _get("x", "T")
    del pets["get"]["operationId"]
    doc["paths"] = {"/pets": pets, "/other": _get("getPets", "T")}
    api = openapi(doc, strict=False).api
    assert api is not None
    paths = {op.name: op.binding(HttpBinding).path for op in api.operations}  # type: ignore[union-attr]
    assert paths["get_pets"] == "/other" and paths["get_pets_2"] == "/pets"


def test_json_strings_need_a_json_media_type() -> None:
    from codapact.core.net import HttpResponse
    from codapact.model.api import HttpResponse as Bound
    from codapact.runtime.protocols.http import HttpAdapter

    adapter = HttpAdapter.__new__(HttpAdapter)
    bound = Bound("200", "result", "text/plain")

    def payload(kind: str) -> Any:
        response = HttpResponse(200, {"Content-Type": kind}, b'"ready"')
        return adapter._payload(cast(Any, None), response, bound, None, "")

    assert payload('text/plain; profile="https://example.org/json"') == '"ready"'
    assert payload("application/problem+json; charset=utf-8") == "ready"


def test_basic_schemes_named_persona_are_allowed() -> None:
    api = openapi(TICKETS).api
    assert api is not None
    api = dataclasses.replace(api, auth_schemes=(AuthScheme("persona", AuthKind.BASIC),))
    with pytest.raises(ConfigError, match="matches no operation"):  # past the auth check
        resolve_personas({"personas": PERSONAS}, api)


def test_option_value_reads_short_options_and_config(
    generated: tuple[Path, Any], tmp_path: Path
) -> None:
    import argparse

    from codapact.runtime import cli_tools

    parser = argparse.ArgumentParser()
    parser.add_argument("-o", "--output")
    parser.add_argument("-v", action="store_true")
    parser.add_argument("--persona")
    parser.add_subparsers().add_parser("json")
    assert (
        cli_tools.option_value(parser, ["-o", "json", "--persona", "b", "json"], "--persona") == "b"
    )
    assert cli_tools.option_value(parser, ["-ojson", "-v", "--persona=c"], "--persona") == "c"
    assert cli_tools.option_value(parser, ["-ojson"], "--output") == "json"

    _, cli = generated
    settings = tmp_path / "alternate.json"
    settings.write_text(json.dumps({"persona": "wiki"}), encoding="utf-8")
    _, out, _ = _run(cli, "--conf", str(settings), "personas")
    assert json.loads(out)["active"] == ["wiki"]


def test_a_merged_delete_verb_stays_destructive() -> None:
    def part(name: str) -> Part:
        done = {"204": {"description": "ok"}}
        document = {
            "openapi": "3.1.0",
            "info": {"title": name, "version": "1"},
            "paths": {"/x": {"post": {"operationId": "delete_session", "responses": done}}},
        }
        api = openapi(document).api
        assert api is not None
        return Part(name, api)

    api = merge([part("alpha"), part("beta")], Diagnostics())
    commands = [c for _, c in derive_commands(api, derive_surface(api)).root.walk()]
    assert len(commands) == 2 and all(c.destructive for c in commands)
