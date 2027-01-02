"""``mcp serve``: every generated command as an MCP tool, through the real MCP SDK."""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
import threading
import time
from collections.abc import Generator
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, override

import anyio
import jsonschema
import mcp_types as types
import pytest
from mcp.client.client import Client
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.shared.exceptions import MCPError

from codapact.core.errors import CodapactError
from codapact.core.net import HttpRequest, HttpResponse
from codapact.pipeline.config import ProjectConfig
from codapact.pipeline.defaults import default_registry
from codapact.pipeline.pipeline import Pipeline
from codapact.runtime import mcp_server, mcp_tools, picking
from codapact.runtime.errors import ApiError, GraphQLResponseError, UntrustedCertificateError
from codapact.runtime.mcp_server import Catalog
from codapact.runtime.protocols.http import decode_text
from tests.integration.test_cli_conformance import EXAMPLES, Example, sample
from tests.support import Petstore, generate_contract, import_generated, json_response, serve

pytestmark = pytest.mark.integration


def generate(example: Example, out: Path, **cli: Any) -> tuple[Path, Any]:
    config = ProjectConfig.load(example.config)
    targets = tuple(
        replace(t, output=out / "python")
        for t in config.targets
        if (t.name or "").startswith("python")
    )
    config = replace(config, targets=targets, cli={**config.cli, "mcp": True, **cli})
    result = Pipeline(default_registry()).run(config)
    assert not result.diagnostics.has_errors, [str(d) for d in result.diagnostics]
    src = out / "python" / "src"
    return src, import_generated(src, example.package)[1]


@pytest.fixture(scope="module", params=EXAMPLES, ids=lambda e: e.program)
def generated(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> Any:
    return generate(request.param, tmp_path_factory.mktemp(request.param.package))[1]


@pytest.fixture(scope="module")
def petstore(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Any]:
    return generate(EXAMPLES[0], tmp_path_factory.mktemp("petstore-mcp"))


@pytest.fixture(autouse=True)
def _no_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("PETSTORE_CREDENTIAL_STORE", "memory")
    monkeypatch.setenv("PETSTORE_TOKEN", "secret")


def catalog(cli: Any, *flags: str, err: io.StringIO | None = None, access: str = "all") -> Catalog:
    parser = cli.build_parser()
    args = cli.RUNTIME.parse(parser, ["mcp", "serve", *flags])
    return mcp_server.build_catalog(
        cli.RUNTIME,
        args,
        parser,
        lambda options: cli.Client(**options),
        cli._api_model(),
        access,
        err or io.StringIO(),
    )


def run_cli(cli: Any, *argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = cli.main(list(argv))
        except SystemExit as exit_:
            code = int(exit_.code or 0)
    return code, out.getvalue(), err.getvalue()


@pytest.fixture
def api_url() -> Generator[str]:
    with serve(Petstore()) as url:
        yield url + "/v1"


# ---------------------------------------------------------------- tools and commands agree


def test_every_tool_sends_what_its_command_sends(generated: Any) -> None:
    server = catalog(generated, "--dry-run", "--tools", "all")
    listed = json.loads(run_cli(generated, "describe")[1])["commands"]
    assert [tool.command for tool in server.tools.values()] == [c["command"] for c in listed]
    compared = 0
    for tool in server.tools.values():
        command = json.loads(run_cli(generated, "describe", *tool.leaf.words)[1])
        jsonschema.Draft202012Validator.check_schema(tool.schema())
        assert list(tool.schema()["properties"])[: len(command["arguments"])] == [
            a["name"] for a in command["arguments"]
        ]
        for wanted in ("required", "every"):
            chosen = [a for a in command["arguments"] if a["required"] or wanted == "every"]
            for group in command.get("requires_one_of", []):
                chosen += [
                    a for a in command["arguments"] if a["flag"] == group[0] and a not in chosen
                ]
            argv, arguments = [], {}
            for argument in chosen:
                text = sample(argument)
                argv += [argument["flag"], *([text] if argument["type"] != "boolean" else [])]
                value = _json_value(argument, text, tool)
                arguments[argument["name"]] = [value] if argument["repeated"] else value
            code, out, err = run_cli(generated, *tool.leaf.words, *argv, "--dry-run")
            outcome = server.call(tool.name, arguments)
            assert outcome.failed == (code != 0), (tool.name, argv, err, outcome.text)
            if code == 0:
                assert json.loads(outcome.text) == json.loads(out), tool.name
                compared += 1
    assert compared


def _json_value(argument: dict[str, Any], text: str, tool: mcp_tools.Tool) -> Any:
    if argument["type"] == "boolean":
        return True
    if "choices" not in argument and argument["type"] != "string":
        return json.loads(text)
    known = {str(v): v for d in tool.schema().get("$defs", {}).values() for v in d.get("enum", ())}
    return known.get(text, text)


def test_null_clears_only_what_the_request_can_carry(generated: Any) -> None:
    server = catalog(generated, "--dry-run", "--tools", "all")
    for tool in server.tools.values():
        for argument in mcp_tools.cli_tools.command_arguments(tool.leaf):
            name = argument["name"]
            text = server.call(tool.name, {name: None}).text
            assert (f"{name} cannot be null" in text) == (not argument.get("nullable")), tool.name


# ---------------------------------------------------------------- access


def test_access_decides_which_tools_exist(petstore: tuple[Path, Any]) -> None:
    cli = petstore[1]
    effects = {
        access: {t.effect for t in catalog(cli, access=access).tools.values()}
        for access in mcp_tools.ACCESS
    }
    assert effects == {
        "read": {"read"},
        "write": {"read", "write"},
        "all": {"read", "write", "destructive"},
    }
    server = catalog(cli, access="read")
    assert "only reads" in server.instructions()
    with pytest.raises(MCPError, match="unknown tool"):
        server.call("pets_delete", {"pet_id": 1})
    hints = {t.name: t.annotations for t in catalog(cli).listed}
    delete, listing = hints["pets_delete"], hints["pets_list"]
    assert delete is not None and delete.destructive_hint and not delete.read_only_hint
    assert listing is not None and listing.read_only_hint and not listing.destructive_hint


def test_read_only_mode_caps_access(
    petstore: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PETSTORE_READ_ONLY", "1")
    code, _, err = run_cli(petstore[1], "mcp", "serve", "--access", "write")
    assert code == 2 and "contradicts read-only mode" in err


# ---------------------------------------------------------------- results


def test_calls_results_and_errors(petstore: tuple[Path, Any], api_url: str) -> None:
    server = catalog(petstore[1], "--base-url", api_url, "--allow-private")
    page = json.loads(server.call("pets_list", {}).text)
    assert len(page["items"]) == 2 and page["next_cursor"]
    every = json.loads(server.call("pets_list", {"max_items": 4, "pick": ["name"]}).text)
    assert every == [{"name": n} for n in ("Miso", "Tofu", "Natto", "Udon")]
    assert json.loads(server.call("pets_list", {"pick": "id"}).text) == [{"id": 1}, {"id": 2}]
    assert json.loads(server.call("pets_get", {"pet_id": 1, "pick": []}).text)["name"] == "Miso"
    gone = server.call("pets_delete", {"pet_id": 1})
    assert not gone.failed and "no content" in gone.text
    for arguments, message in (
        ({"pet_id": 99}, "pets_get failed"),
        ({"pet_id": "x"}, "invalid input: pet_id: expected"),
        ({}, "missing required argument"),
        ({"petid": 1}, "unknown arguments: petid; did you mean pet_id?"),
        ({"zzz": 1}, "unknown arguments: zzz"),
        ({"pet_id": 1, "pick": 3}, "pick must be a list"),
    ):
        outcome = server.call("pets_get", arguments)
        assert outcome.failed and message in outcome.text, outcome.text
    for bad in (0, "2", True):
        assert "at least 1" in server.call("pets_list", {"max_items": bad}).text
    assert not server.call("pets_list", {"max_items": None, "pick": None}).failed


def test_an_unknown_pick_fails_a_read_and_annotates_a_write(
    petstore: tuple[Path, Any], api_url: str
) -> None:
    server = catalog(petstore[1], "--base-url", api_url, "--allow-private")
    for arguments in ({"pick": ["nme"]}, {"pick": ["nme"], "max_items": 3}):
        outcome = server.call("pets_list", arguments)
        assert outcome.failed and "no result has the key 'nme'; did you mean name?" in outcome.text
    for arguments in ({"pick": ["owner"]}, {"pick": ["owner"], "max_items": 3}):
        outcome = server.call("pets_list", arguments)
        assert json.loads(outcome.text)[0] == {"owner": None}
        assert "No result has 'owner'" in outcome.note
    outcome = server.call("pets_create", {"name": "Zed", "pick": ["nme"]})
    assert not outcome.failed and json.loads(outcome.text)["name"] == "Zed"
    assert "do not repeat the call" in outcome.note
    assert outcome.note in str(server.content(outcome)[-1])
    outcome = server.call("pets_create", {"name": "Zed", "pick": ["name"]})
    assert json.loads(outcome.text) == {"name": "Zed"} and not outcome.note

    options = ("--base-url", api_url, "--allow-private")
    code, out, err = run_cli(petstore[1], *options, "pets", "create", "--name", "Z", "--pick", "x")
    assert code == 0 and json.loads(out)["name"] == "Z" and "warning: pick: no result" in err
    words = ("pets", "create", "--name", "Q", "--extract", "nope", "--pick", "x")
    code, out, err = run_cli(petstore[1], *options, *words)
    assert code == 0 and json.loads(out)["name"] == "Q" and err.count("warning") == 1
    for more in ((), ("--all", "-o", "jsonl"), ("--all",), ("--extract", "items[]")):
        words = ("pets", "list", *more, "--pick", "nme")
        code, _, err = run_cli(petstore[1], *options, *words)
        assert code == 2 and "did you mean name?" in err, more
    for more in (("--all",), ("--all", "-o", "jsonl"), ()):  # declared, but no pet has one
        code, out, err = run_cli(petstore[1], *options, "pets", "list", *more, "--pick", "owner")
        assert code == 0 and '"owner"' in out, err
    for more in (("--all", "-o", "jsonl"), ("--all",)):
        code, out, _ = run_cli(petstore[1], *options, "pets", "list", *more, "--pick", "id,nme")
        assert code == 2 and not out, more
    code, _, err = run_cli(petstore[1], "pets", "list", "--extract", "a[*]", "--pick", "id")
    assert code == 2 and "invalid --extract step" in err
    code, _, err = run_cli(petstore[1], "pets", "list", "--pick", "a[*]")
    assert code == 2 and "pick cannot read" in err


def test_paged_calls_with_an_unknown_pick_say_what_is_certain(
    petstore: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = petstore[1]
    pets = Petstore()
    pets.pets[2]["tag"] = "cat"  # the first pet has no tag to look in, this one lacks the key
    with serve(pets) as url:
        _check_unknown_picks(cli, url + "/v1", monkeypatch)


def _check_unknown_picks(cli: Any, url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    server = catalog(cli, "--base-url", url, "--allow-private")
    listing = server.tools["pets_list"]
    monkeypatch.setattr(picking, "EARLY", 1)
    server.session.max_chars = 20
    cut = server.call("pets_list", {"max_items": 4, "pick": ["tag.x"]})
    assert not cut.failed and cut.partial and "read so far" in cut.note
    writing = replace(listing, effect="write")
    monkeypatch.setitem(server.tools, "pets_list", writing)
    made = server.call("pets_list", {"max_items": 2, "pick": ["nme"]})
    assert not made.failed and "do not repeat the call" in made.note
    runtime = cli.RUNTIME
    args = argparse.Namespace(meta={"read_only": False, "operation": "list_pets"}, pick="nme")
    keep = runtime._picker(args, items=True)
    keep.item({"id": 1})
    err = io.StringIO()
    assert runtime._picked(args, keep.check, err, "whole") == "whole"
    assert list(runtime._rows(args, [{"id": 1}], (), err)) == [{"nme": None}]
    assert "warning: pick: no result has the key 'nme'" in err.getvalue()


def test_boilerplate_is_left_out_unless_picked_or_kept(
    petstore: tuple[Path, Any], api_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = petstore[1]
    monkeypatch.setattr(cli, "RUNTIME", replace(cli.RUNTIME, slim=("name",)))
    server = catalog(cli, "--base-url", api_url, "--allow-private")
    assert "unless pick names them: name." in server.instructions()
    assert "name" not in json.loads(server.call("pets_get", {"pet_id": 1}).text)
    picked = server.call("pets_get", {"pet_id": 1, "pick": ["name"]})
    assert json.loads(picked.text) == {"name": "Miso"}
    monkeypatch.setenv("PETSTORE_SLIM", "0")
    kept = catalog(cli, "--base-url", api_url, "--allow-private")
    assert "name" in json.loads(kept.call("pets_get", {"pet_id": 1}).text)
    assert "unless pick" not in kept.instructions()


def test_a_long_result_is_cut_and_says_so(petstore: tuple[Path, Any], api_url: str) -> None:
    flags = ("--base-url", api_url, "--allow-private", "--max-result-chars", "20")
    server = catalog(petstore[1], *flags)
    first, note = server.content(server.call("pets_list", {}))
    assert isinstance(first, types.TextContent) and len(first.text) == 20
    assert isinstance(note, types.TextContent) and "first 20 of" in note.text
    server.session.max_chars = 60
    result = server.call("pets_list", {"max_items": 4, "pick": ["name"]})
    assert result.partial and len(json.loads(result.text)) == 4
    note = server.content(result)[1]
    assert isinstance(note, types.TextContent) and "of more characters" in note.text
    with pytest.raises(CodapactError, match="at least 1"):
        catalog(petstore[1], "--max-result-chars", "0")


def test_signing_in_again_needs_no_restart(
    petstore: tuple[Path, Any], api_url: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cli = petstore[1]
    settings = tmp_path / "settings.json"
    settings.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("PETSTORE_TOKEN", "wrong")
    server = catalog(cli, "--base-url", api_url, "--allow-private")
    outcome = server.call("pets_get", {"pet_id": 1})
    assert outcome.failed and "--base-url URL auth login" in outcome.text
    monkeypatch.setenv("PETSTORE_TOKEN", "secret")
    assert not server.call("pets_get", {"pet_id": 1}).failed
    flags = ("--profile", "default", "--base-url", api_url, "--config", str(settings))
    command = catalog(cli, *flags).session.command("auth login")
    wanted = "--profile default --base-url URL auth login"
    assert command.startswith("uvx petstore --config ") and command.endswith(wanted)


def test_a_bug_or_a_file_result_does_not_end_the_server(
    petstore: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    err = io.StringIO()
    server = catalog(petstore[1], err=err)
    tool = server.tools["pets_get"]
    results: list[Any] = [RuntimeError("secret detail"), b"text", b"\xff\x00", "plain"]
    results.append(decode_text(b"caf\xe9", "text/csv"))

    def handler(_client: Any, _args: Any) -> Any:
        result = results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setitem(tool.leaf.parser._defaults, "handler", handler)
    failed = server.call("pets_get", {"pet_id": 1})
    assert failed.failed and "RuntimeError" in failed.text and "secret" not in failed.text
    assert "secret detail" in err.getvalue()
    assert server.call("pets_get", {"pet_id": 1}).text == "text"
    assert "uvx petstore --save FILE pets get" in server.call("pets_get", {"pet_id": 1}).text
    assert server.call("pets_get", {"pet_id": 1}).text == "plain"
    assert "a file of 4 bytes" in server.call("pets_get", {"pet_id": 1}).text
    monkeypatch.setattr(type(server.session.runtime), "saves_files", lambda _: False)
    results.append(bytearray(b"\xff\x00"))
    shown = server.call("pets_get", {"pet_id": 1}).text
    assert shown.endswith("uvx petstore -o raw pets get ... > FILE")


def test_failures_say_what_a_person_can_do(
    petstore: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    server = catalog(petstore[1], "--base-url", "http://127.0.0.1:9/v1", "--allow-private")
    outcome = server.call("pets_get", {"pet_id": 1})
    assert outcome.failed and "--base-url URL doctor" in outcome.text

    def untrusted(_client: Any, _args: Any) -> Any:
        raise UntrustedCertificateError("nas.lan:443", "ab" * 32)

    tool = server.tools["pets_get"]
    monkeypatch.setitem(tool.leaf.parser._defaults, "handler", untrusted)
    monkeypatch.delenv("PETSTORE_CREDENTIAL_STORE")
    outcome = server.call("pets_get", {"pet_id": 1})
    assert "--base-url URL trust add nas.lan:443, which" in outcome.text
    monkeypatch.undo()
    monkeypatch.setenv("PETSTORE_CREDENTIAL_STORE", "memory")
    monkeypatch.delenv("PETSTORE_TOKEN", raising=False)
    outcome = catalog(petstore[1]).call("pets_get", {"pet_id": 1})
    assert outcome.failed and "To sign in" in outcome.text


def test_many_mismatches_are_summed_up(petstore: tuple[Path, Any]) -> None:
    err = io.StringIO()
    pets = [{"id": n, "name": n} for n in range(9)]
    with serve(lambda _request: json_response(200, {"items": pets})) as url:
        server = catalog(petstore[1], "--base-url", url, "--allow-private", err=err)
        assert len(json.loads(server.call("pets_list", {}).text)["items"]) == 9
    assert "more mismatches" in err.getvalue()


def notes_cli(tmp_path: Path, paths: dict[str, Any], shape: Any = None, **document: Any) -> Any:
    contract = tmp_path / "c.json"
    body = {
        "openapi": "3.1.0",
        "info": {"title": "Notes", "version": "1"},
        "servers": [{"url": "https://notes.example.com"}],
        "paths": paths,
        **document,
    }
    contract.write_text(json.dumps(body), encoding="utf-8")
    targets = ("python", "python-cli")
    generate_contract(contract, tmp_path, package="notes", targets=targets, shape=shape)
    cli = import_generated(tmp_path / "python" / "src", "notes")[1]
    cli.RUNTIME = replace(cli.RUNTIME, mcp={})
    return cli


def test_a_schema_allows_null_only_where_it_is_sent(tmp_path: Path) -> None:
    text = {"type": ["string", "null"]}
    alias = {"$ref": "#/components/schemas/Text"}
    body = {"type": "object", "properties": {"note": text}}
    operation = {
        "operationId": "save",
        "parameters": [
            {"name": "q", "in": "query", "schema": text},
            {"name": "named", "in": "query", "required": True, "schema": alias},
        ],
        "requestBody": {"content": {"application/json": {"schema": body}}},
        "responses": {"204": {"description": "ok"}},
    }
    schemas = {"schemas": {"Text": text}}
    cli = notes_cli(tmp_path, {"/notes": {"post": operation}}, components=schemas)
    server = catalog(cli, "--dry-run")
    schema = server.tools["save"].schema()
    assert schema["properties"]["q"] == {"type": "string"}
    assert {"type": "null"} in schema["properties"]["note"]["anyOf"]
    named = jsonschema.Draft202012Validator(
        {**schema["properties"]["named"], "$defs": schema.get("$defs", {})}
    )
    assert named.is_valid("x") and not named.is_valid(None)
    outcome = server.call("save", {})
    assert outcome.failed and outcome.text == "missing required arguments: named"
    settings = tmp_path / "settings.json"
    settings.write_text('{"defaults": {"named": "me"}}', encoding="utf-8")
    server = catalog(cli, "--dry-run", "--config", str(settings))
    assert "required" not in server.tools["save"].schema()
    assert not server.call("save", {}).failed
    settings.write_text("{}", encoding="utf-8")
    assert server.call("save", {}).text == "missing required arguments: named"


def test_commands_with_similar_names_keep_their_own_handler(tmp_path: Path) -> None:
    def operation(name: str) -> dict[str, Any]:
        return {"operationId": name, "responses": {"204": {"description": "ok"}}}

    contract = {
        "/daily": {"get": operation("daily_summary")},
        "/all": {"delete": operation("summary")},
    }
    groups = {"daily_summary": "reports", "summary": "reports_daily"}
    cli = notes_cli(tmp_path, contract, shape=[{"group": {"operations": groups}}])
    server = catalog(cli, "--dry-run")
    assert len(server.tools) == 2
    for tool in server.tools.values():
        request = json.loads(server.call(tool.name, {}).text)
        assert request["method"] == ("GET" if tool.effect == "read" else "DELETE"), tool.name


def test_a_tool_never_runs_another_operation(
    petstore: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch, api_url: str
) -> None:
    server = catalog(petstore[1], "--base-url", api_url, "--allow-private", access="read")

    def mixed_up(client: Any, args: Any) -> Any:
        return client.pets.delete(pet_id=args.p_pet_id)

    monkeypatch.setitem(server.tools["pets_get"].leaf.parser._defaults, "handler", mixed_up)
    outcome = server.call("pets_get", {"pet_id": 1})
    assert outcome.failed and "refused" in outcome.text


def test_logging_out_or_in_again_reaches_a_running_server(
    petstore: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cli, sent = petstore[1], []

    def answer(request: HttpRequest) -> HttpResponse:
        sent.append({k.lower(): v for k, v in request.headers.items()}["authorization"])
        return json_response(200, {"id": 1, "name": "Miso"})

    monkeypatch.delenv("PETSTORE_TOKEN")
    monkeypatch.setenv("PETSTORE_CREDENTIAL_STORE", "file")
    scheme = cli._api_model().auth_schemes[0].name
    store = cli.RUNTIME.credential_store()
    store.save(scheme, {"type": "token", "secret": "one"})
    with serve(answer) as url:
        server = catalog(cli, "--base-url", url, "--allow-private")
        assert not server.call("pets_get", {"pet_id": 1}).failed
        shared = server.session._shared
        assert not server.call("pets_get", {"pet_id": 1}).failed
        assert server.session._shared is shared
        store.save(scheme, {"type": "token", "secret": "two"})
        assert not server.call("pets_get", {"pet_id": 1}).failed
        store.delete(scheme)
        assert "To sign in" in server.call("pets_get", {"pet_id": 1}).text
        (store.inner.path).write_text("not json", encoding="utf-8")
        assert "cannot read credential store" in server.call("pets_get", {"pet_id": 1}).text
    assert sent == ["Bearer one", "Bearer one", "Bearer two"]


def test_settings_that_do_not_resolve_never_fall_back_to_the_old_ones(
    petstore: tuple[Path, Any], tmp_path: Path, api_url: str
) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"base_url": api_url, "allow_private": True}), encoding="utf-8")
    server = catalog(petstore[1], "--config", str(settings))
    assert not server.call("pets_get", {"pet_id": 1}).failed
    settings.write_text('{"base_url": "https://x.example", "timeout": "soon"}', encoding="utf-8")
    for _ in range(2):
        assert "timeout must be" in server.call("pets_get", {"pet_id": 1}).text


def test_a_key_in_the_base_url_is_not_repeated(petstore: tuple[Path, Any]) -> None:
    server = catalog(petstore[1], "--base-url", "https://x.example/bot1:hunter2")
    assert server.session.command("doctor") == "uvx petstore --base-url URL doctor"


def test_error_bodies_and_graphql_messages_are_masked(
    petstore: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    server = catalog(petstore[1])
    handlers = server.tools["pets_get"].leaf.parser._defaults
    for error, shown in (
        (ApiError("get", 400, None, b'{"e":{"access_token":"hunter2"}}'), "***"),
        (ApiError("get", 400, None, b"token=hunter2"), "***"),
        (ApiError("get", 400, None, b"\xff\x00"), "2 bytes of binary data"),
        (GraphQLResponseError("get", [{"message": "access_token=hunter2"}], None), "***"),
    ):

        def fail(_client: Any, _args: Any, error: Exception = error) -> Any:
            raise error

        monkeypatch.setitem(handlers, "handler", fail)
        text = server.call("pets_get", {"pet_id": 1}).text
        assert shown in text and "hunter2" not in text


def test_a_bad_pick_fails_before_the_request(petstore: tuple[Path, Any]) -> None:
    server = catalog(petstore[1], "--base-url", "http://127.0.0.1:9/v1", "--allow-private")
    text = server.call("pets_get", {"pet_id": 1, "pick": ["a[*].id"]}).text
    assert text.startswith("pick cannot read 'a[*].id'")


def test_each_call_gets_its_own_hooks_and_arguments(
    petstore: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch, api_url: str
) -> None:
    seen = []

    class Remembers:
        def __init__(self, args: Any) -> None:
            seen.append((args.command_words, args.p_pet_id))
            self.sent: Any = None

        def before(self, _operation: Any, arguments: dict[str, Any]) -> dict[str, Any]:
            assert self.sent is None  # state of another call
            self.sent = arguments["pet_id"]
            return arguments

    extension = SimpleNamespace(hooks=lambda args: [Remembers(args)])
    monkeypatch.setattr(type(petstore[1].RUNTIME), "loaded_extensions", lambda _self: [extension])
    server = catalog(petstore[1], "--base-url", api_url, "--allow-private")
    for number in (1, 2):
        assert json.loads(server.call("pets_get", {"pet_id": number}).text)["id"] == number
    assert seen == [("pets_get", 1), ("pets_get", 2)]


def test_extensions_neither_break_the_protocol_nor_the_options(
    petstore: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def add_options(group: Any, _hidden: bool) -> None:
        print("loading")
        group.add_argument("--tools", default=argparse.SUPPRESS)

    extension = SimpleNamespace(add_options=add_options)
    monkeypatch.setattr(type(petstore[1].RUNTIME), "loaded_extensions", lambda _self: [extension])
    setup = ("mcp", "config", "--client", "cursor", "--tools", "search")
    code, out, err = run_cli(petstore[1], "--tools", "hammer", *setup)
    assert code == 0 and "loading" in err
    words = json.loads(out)["mcpServers"]["petstore"]["args"]
    assert words[-6:] == ["--tools", "hammer", "mcp", "serve", "--tools", "search"]


def test_read_only_mode_turned_on_later_stops_writing(
    petstore: tuple[Path, Any], tmp_path: Path, api_url: str
) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text("{}", encoding="utf-8")
    flags = ("--config", str(settings), "--base-url", api_url, "--allow-private")
    server = catalog(petstore[1], *flags)
    settings.write_text('{"read_only": true}', encoding="utf-8")
    outcome = server.call("pets_delete", {"pet_id": 1})
    assert outcome.failed and "read-only mode is on" in outcome.text
    assert not server.call("pets_get", {"pet_id": 1}).failed


def test_secrets_in_failures_stay_out_of_the_answer(
    petstore: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PETSTORE_TOKEN")
    script = "import sys; sys.exit('hunter2')"
    monkeypatch.setenv("PETSTORE_TOKEN_COMMAND", f'"{sys.executable}" -c "{script}"')
    err = io.StringIO()
    outcome = catalog(petstore[1], err=err).call("pets_get", {"pet_id": 1})
    assert outcome.failed and "exited 1" in outcome.text and "hunter2" not in outcome.text
    assert "hunter2" in err.getvalue()

    monkeypatch.setenv("PETSTORE_TOKEN", "secret")
    body = {"code": 9, "message": "no", "token": "hunter2"}
    with serve(lambda _request: json_response(404, body)) as url:
        server = catalog(petstore[1], "--base-url", url, "--allow-private")
        outcome = server.call("pets_get", {"pet_id": 1})
    assert outcome.failed and '"no"' in outcome.text and "hunter2" not in outcome.text


def test_a_dry_run_shows_where_missing_credentials_go(
    petstore: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PETSTORE_TOKEN")
    server = catalog(petstore[1], "--dry-run")
    request = json.loads(server.call("pets_get", {"pet_id": 1}).text)
    assert "$PETSTORE" in request["headers"]["Authorization"]


def test_settings_file_defaults_fill_arguments(petstore: tuple[Path, Any], tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"defaults": {"pet-id": 7}}), encoding="utf-8")
    server = catalog(petstore[1], "--dry-run", "--config", str(settings))
    assert "required" not in server.tools["pets_get"].schema()
    assert json.loads(server.call("pets_get", {}).text)["url"].endswith("/pets/7")
    settings.write_text("{}", encoding="utf-8")
    assert server.call("pets_get", {}).text == "missing required arguments: pet_id"


def test_parallel_calls_keep_results_and_warnings_apart(petstore: tuple[Path, Any]) -> None:
    active, most, lock = 0, 0, threading.Lock()

    def slow(request: HttpRequest) -> HttpResponse:
        nonlocal active, most
        with lock:
            active += 1
            most = max(most, active)
        time.sleep(0.05)
        with lock:
            active -= 1
        number = int(request.url.rsplit("/", 1)[1])
        odd = number % 2
        return json_response(200, {"id": number, "name": number if odd else f"pet {number}"})

    err = io.StringIO()
    with serve(slow) as url:
        flags = ("--base-url", url + "/v1", "--allow-private")
        server = mcp_server.build_server(catalog(petstore[1], *flags, err=err))
        found: dict[int, Any] = {}

        async def call(client: Client, number: int, found: dict[int, Any] = found) -> None:
            result = await client.call_tool("pets_get", {"pet_id": number})
            block = result.content[0]
            assert isinstance(block, types.TextContent)
            found[number] = json.loads(block.text)

        async def main(server: Any = server) -> None:
            async with Client(server) as client, anyio.create_task_group() as group:
                for number in range(24):
                    group.start_soon(call, client, number)

        anyio.run(main)
        assert {n: r["id"] for n, r in found.items()} == {n: n for n in range(24)}
    assert 1 < most <= mcp_server.MAX_PARALLEL
    names = [line for line in err.getvalue().splitlines() if "expected a string" in line]
    assert len(names) == 12 and all("petstore: warning: pets_get:" in line for line in names)


# ---------------------------------------------------------------- search mode


def test_search_mode_finds_and_calls_tools(petstore: tuple[Path, Any]) -> None:
    server = catalog(petstore[1], "--tools", "search", "--dry-run")
    names = [tool.name for tool in server.listed]
    assert names == ["find_tools", "call_read_tool", "call_write_tool"]
    assert "Areas: " in server.instructions()
    found = json.loads(server.call("find_tools", {"query": "delete a pet"}).text)
    assert found[0]["name"] == "pets_delete" and found[0]["input_schema"]["required"] == ["pet_id"]
    exact = json.loads(server.call("find_tools", {"query": "pets_get", "limit": 1}).text)
    assert [t["name"] for t in exact] == ["pets_get"]
    assert "nothing matches" in server.call("find_tools", {"query": "zebra"}).text
    assert server.call("find_tools", {"query": 3}).failed

    call = {"name": "pets_get", "arguments": {"pet_id": 3}}
    request = json.loads(server.call("call_read_tool", call).text)
    assert request["method"] == "GET" and request["url"].endswith("/pets/3")
    assert "needs call_read_tool" in server.call("call_write_tool", call).text
    delete = {"name": "pets_delete", "arguments": {"pet_id": 3}}
    assert "needs call_write_tool" in server.call("call_read_tool", delete).text
    assert json.loads(server.call("call_write_tool", delete).text)["method"] == "DELETE"
    assert "no tool named" in server.call("call_read_tool", {"name": "nope"}).text
    for bad in ([1], [], False, 0, "", None):
        text = server.call("call_read_tool", {**call, "arguments": bad}).text
        assert "must be an object" in text
    with pytest.raises(MCPError, match="unknown tool"):
        server.call("pets_get", {"pet_id": 3})


def test_search_mode_keeps_to_the_access_level(petstore: tuple[Path, Any]) -> None:
    server = catalog(petstore[1], "--tools", "search", access="read")
    assert [tool.name for tool in server.listed] == ["find_tools", "call_read_tool"]
    with pytest.raises(MCPError):
        server.call("call_write_tool", {"name": "pets_delete", "arguments": {"pet_id": 1}})
    delete = {"name": "pets_delete", "arguments": {"pet_id": 1}}
    assert "no tool named" in server.call("call_read_tool", delete).text


def test_search_leaves_out_schemas_that_do_not_fit(petstore: tuple[Path, Any]) -> None:
    server = catalog(petstore[1], "--tools", "search", "--max-result-chars", "300")
    found = json.loads(server.call("find_tools", {"query": "pets"}).text)
    assert any("schema left out" in tool.get("note", "") for tool in found)
    one = {"query": "pets_get", "limit": 1}
    found = json.loads(server.call("find_tools", one).text)
    assert "higher --max-result-chars" in found[0]["note"]


def test_auto_searches_only_a_large_catalog(
    petstore: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert catalog(petstore[1]).index is None
    monkeypatch.setattr(mcp_server, "DIRECT_TOOLS", 0)
    assert catalog(petstore[1]).index is not None
    assert catalog(petstore[1], "--tools", "all").index is None


# ---------------------------------------------------------------- the process


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_stdio_server(petstore: tuple[Path, Any], api_url: str, mode: Any) -> None:
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-m", "petstore", "mcp", "serve", "--base-url", api_url, "--allow-private"],
        env={
            **{k: v for k, v in os.environ.items() if k != "PETSTORE_TOKEN"},
            "PYTHONPATH": str(petstore[0]),
            "PETSTORE_CREDENTIAL_STORE": "memory",
            # A credential command shares the server's stdin and stdout unless kept apart.
            "PETSTORE_TOKEN_COMMAND": f'"{sys.executable}" -c "print(chr(115)+\'ecret\')"',
        },
    )

    async def main() -> None:
        # The default errlog is sys.stderr from when mcp was imported, which pytest closes
        # after the first run in a process (mutmut runs the suite more than once).
        transport = stdio_client(parameters, errlog=sys.stderr)
        async with Client(transport, mode=mode) as client:
            tools = (await client.list_tools()).tools
            assert {t.name for t in tools} >= {"pets_list", "pets_get"}
            assert "pets_delete" not in {t.name for t in tools}
            result = await client.call_tool("pets_get", {"pet_id": 2})
            assert not result.is_error, result.content
            assert '"Tofu"' in str(result.content[0])
            assert (await client.call_tool("pets_get", {"pet_id": 99})).is_error

    anyio.run(main)


def test_a_server_never_asks_on_the_terminal(
    petstore: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from codapact.runtime import cli as runtime_cli

    monkeypatch.setattr(runtime_cli, "_interactive", lambda: True)
    monkeypatch.setattr(runtime_cli, "_console", lambda: True)
    runtime = replace(petstore[1].RUNTIME, unattended=True)
    assert petstore[1].RUNTIME._can_ask()
    assert not runtime._can_ask()
    options = runtime.resolve(petstore[1].build_parser().parse_args(["mcp", "serve"]))[0]
    assert options["auth"].providers[-1].ask is None
    assert options["trust"].ask is None and options["private_access"].ask is None


def test_serve_runs_until_the_client_leaves(
    petstore: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    class Terminal(io.StringIO):
        @override
        def isatty(self) -> bool:
            return True

    ran = []
    monkeypatch.setattr(mcp_server.anyio, "run", ran.append)
    monkeypatch.setattr(sys, "stdin", Terminal())
    out, err = Terminal(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        assert petstore[1].main(["mcp", "serve"]) == 0
    assert ran and "an MCP client normally runs this" in err.getvalue()


def test_missing_extra_names_the_command_that_works(
    petstore: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delitem(sys.modules, "codapact.runtime.mcp_server")
    monkeypatch.delattr("codapact.runtime.mcp_server")
    monkeypatch.setitem(sys.modules, "mcp_types", None)
    code, _, err = run_cli(petstore[1], "mcp", "serve")
    assert code == 2 and 'uvx --from "petstore[mcp]" petstore mcp serve' in err


# ---------------------------------------------------------------- setup and generation


def test_config_prints_each_client_setup(petstore: tuple[Path, Any]) -> None:
    cli = petstore[1]
    code, out, _ = run_cli(cli, "mcp", "config", "--client", "claude-code", "--access", "write")
    assert code == 0 and out == (
        "claude mcp add --scope user --transport stdio petstore -- "
        'uvx --from "petstore[mcp]" petstore mcp serve --tools all --access write\n'
    )
    out = run_cli(cli, "mcp", "config", "--client", "copilot", "--tools", "search")[1]
    assert out.startswith("copilot mcp add petstore -- uvx") and "--tools search" in out
    import tomllib

    server = tomllib.loads(run_cli(cli, "mcp", "config", "--client", "codex")[1])["mcp_servers"]
    assert server["petstore"]["command"] == "uvx" and server["petstore"]["args"][-1] == "all"
    desktop = json.loads(run_cli(cli, "mcp", "config", "--client", "claude-desktop")[1])
    assert desktop["mcpServers"]["petstore"]["args"][-1] == "auto"
    vscode = json.loads(run_cli(cli, "mcp", "config", "--client", "vscode")[1])
    assert vscode["servers"]["petstore"]["type"] == "stdio"


def test_config_keeps_the_safety_options(petstore: tuple[Path, Any]) -> None:
    cli = petstore[1]
    setup = ("mcp", "config", "--client", "cursor")
    code, _, err = run_cli(cli, *setup, "--access", "all", "--read-only")
    assert code == 2 and "contradicts read-only mode" in err
    out = run_cli(cli, *setup, "--read-only", "--dry-run", "--timeout", "5")[1]
    words = json.loads(out)["mcpServers"]["petstore"]["args"]
    given = ["--dry-run", "--timeout", "5.0", "--read-only"]
    assert words[-8:] == [*given, "mcp", "serve", "--tools", "auto"]
    for flags in (("--pick", "id"), ("--extract", "items"), ("-o", "table"), ("--save", "x")):
        assert "does not apply to mcp" in run_cli(cli, "mcp", "serve", *flags)[2]


def test_package_and_readme_offer_the_server(petstore: tuple[Path, Any]) -> None:
    root = petstore[0].parent
    assert 'mcp = ["codapact[mcp]"]' in (root / "pyproject.toml").read_text(encoding="utf-8")
    assert "## MCP server" in (root / "README.md").read_text(encoding="utf-8")


def test_without_cli_mcp_nothing_changes(tmp_path: Path) -> None:
    src, cli = generate(EXAMPLES[0], tmp_path, mcp=False)
    assert run_cli(cli, "mcp")[0] == 2
    assert "mcp" not in (src.parent / "pyproject.toml").read_text(encoding="utf-8")
    assert "mcp" not in (src / "petstore" / "cli.py").read_text(encoding="utf-8")


def test_a_pick_a_closed_contract_rules_out_sends_nothing(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = generate(EXAMPLES[1], tmp_path_factory.mktemp("library-pick"))[1]
    monkeypatch.setenv("LIBRARY_TOKEN", "secret")
    sent: list[HttpRequest] = []

    def answer(request: HttpRequest) -> HttpResponse:
        sent.append(request)
        return json_response(200, {"data": {"books": [{"id": "1", "titel": "x"}]}})

    with serve(answer) as url:
        options = ("--base-url", url, "--allow-private", "--response-validation", "off")
        code, out, err = run_cli(cli, *options, "book-titles", "--pick", "titel")
        assert code == 2 and not out and "does not allow the key 'titel'; did you mean title" in err
        server = catalog(cli, *options)
        tool = server.tools["book_titles"]
        outcome = server.call(tool.name, {"pick": ["titel"]})
        assert outcome.failed and "did you mean title" in outcome.text and not sent
        # A hook that changes results may add the key.
        hook = SimpleNamespace(after=lambda _operation, result: result)
        extension = SimpleNamespace(hooks=lambda _args: [hook])
        monkeypatch.setattr(type(cli.RUNTIME), "loaded_extensions", lambda _self: [extension])
        code, out, err = run_cli(cli, *options, "book-titles", "--pick", "titel")
        assert code == 0 and "x" in out and len(sent) == 1, err
