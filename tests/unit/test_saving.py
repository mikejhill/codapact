"""``--save FILE`` and results that are files: every byte arrives, or the command fails."""

from __future__ import annotations

import argparse
import dataclasses
import json
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest

from codapact.core.errors import CodapactError
from codapact.core.net import HttpRequest, HttpResponse
from codapact.runtime import saving
from codapact.runtime.selftest import Case
from tests.support import generate_contract, import_generated, serve
from tests.unit.test_bundle_e2e import Fake
from tests.unit.test_multi_source import _run

pytestmark = pytest.mark.unit

PNG = b"\x89PNG\r\n\x1a\n\x00\xff\xfe\x80"


def _returns(media: str, schema: dict[str, Any]) -> dict[str, Any]:
    return {"200": {"description": "ok", "content": {media: {"schema": schema}}}}


FILE = _returns("application/octet-stream", {"type": "string", "format": "binary"})
NUMBERS = {"type": "array", "items": {"type": "object", "properties": {"id": {"type": "integer"}}}}
CONTRACT = {
    "openapi": "3.0.3",
    "info": {"title": "Files", "version": "1"},
    "servers": [{"url": "http://127.0.0.1"}],
    "paths": {
        "/image": {"get": {"operationId": "getImage", "responses": FILE}},
        "/note": {"get": {"operationId": "getNote", "responses": FILE}},
        "/empty": {"get": {"operationId": "getEmpty", "responses": FILE}},
        "/exports": {"post": {"operationId": "createExport", "responses": FILE}},
        "/report": {
            "get": {
                "operationId": "getReport",
                "responses": _returns("text/csv", {"type": "string"}),
            }
        },
        "/items": {
            "get": {"operationId": "listItems", "responses": _returns("application/json", NUMBERS)}
        },
        "/drafts": {
            "get": {
                "operationId": "listDrafts",
                "parameters": [{"name": "save", "in": "query", "schema": {"type": "string"}}],
                "responses": _returns("application/json", NUMBERS),
            }
        },
    },
}
BODIES = {
    "/note": b"caf\xc3\xa9",
    "/empty": b"",
    "/report": b"a,b\r\n1,2\r\n",
    "/items": b'[{"id":1},{"id":2}]',
    "/drafts": b'[{"id":3}]',
}


class Cli:
    """The generated CLI against a local server that records the paths asked for."""

    def __init__(self, module: Any, url: str, paths: list[str]) -> None:
        self.module, self.url, self.paths = module, url, paths

    def __call__(self, *argv: str) -> tuple[int, str, str]:
        return _run(self.module, "--allow-private", "--base-url", self.url, *argv)


@pytest.fixture(scope="module")
def generated(tmp_path_factory: pytest.TempPathFactory) -> Any:
    root = tmp_path_factory.mktemp("files")
    contract = root / "openapi.json"
    contract.write_text(json.dumps(CONTRACT), encoding="utf-8")
    generate_contract(contract, root / "out", package="files_api")
    source = next((root / "out").rglob("files_api/cli.py")).parent.parent
    return import_generated(source, "files_api")[1]


@pytest.fixture
def cli(generated: Any) -> Generator[Cli]:
    paths: list[str] = []

    def answer(request: HttpRequest) -> HttpResponse:
        path = request.url.removeprefix("http://127.0.0.1")
        paths.append(path)
        body = BODIES.get(path.split("?")[0], PNG)
        kind = "application/json" if body[:1] == b"[" else "application/octet-stream"
        return HttpResponse(200, {"Content-Type": kind}, body)

    with serve(answer) as url:
        yield Cli(generated, url, paths)


@pytest.mark.parametrize("fmt", ["json", "jsonl", "yaml", "table"])
def test_a_file_is_an_error_instead_of_ruined_text(cli: Cli, fmt: str) -> None:
    code, out, err = cli("-o", fmt, "get-image")
    assert code == 2 and out == ""
    assert f"a file of {len(PNG)} bytes" in err and "--save FILE get-image ..." in err
    assert "repeats the change" not in err


def test_a_change_that_returned_a_file_warns_against_running_it_again(cli: Cli) -> None:
    code, _, err = cli("create-export")
    assert code == 2 and "already sent, so running it again repeats the change" in err


def test_bytes_that_are_text_still_print(cli: Cli) -> None:
    assert cli("get-note")[:2] == (0, '"café"\n')


def test_save_keeps_every_byte_and_says_where(cli: Cli, tmp_path: Path) -> None:
    target = tmp_path / "a.png"
    code, out, _ = cli("get-image", "--save", str(target))
    assert code == 0 and target.read_bytes() == PNG
    assert json.loads(out) == {"saved": str(target), "bytes": len(PNG)}


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (("get-empty",), b""),
        (("get-report",), b"a,b\r\n1,2\r\n"),
        (("list-items",), b'[{"id":1},{"id":2}]\n'),
        (("-o", "jsonl", "list-items"), b'{"id":1}\n{"id":2}\n'),
        (("--query", "[0].id", "list-items"), b"1\n"),
    ],
)
def test_save_works_for_every_result(
    cli: Cli, tmp_path: Path, argv: tuple[str, ...], expected: bytes
) -> None:
    target = tmp_path / "result"
    assert cli("--save", str(target), *argv)[0] == 0
    assert target.read_bytes() == expected


def test_a_bad_destination_fails_before_the_request(cli: Cli, tmp_path: Path) -> None:
    taken = tmp_path / "taken"
    taken.write_text("mine", encoding="utf-8")
    for name, problem in (
        (str(taken), "already exists"),
        (str(tmp_path), "already exists"),
        (str(tmp_path / "no" / "x"), "there is no folder"),
        ("-", "-o raw writes to stdout"),
        ("", "needs a file name"),
    ):
        code, _, err = cli("--save", name, "create-export")
        assert code == 2 and problem in err
    assert cli.paths == [] and taken.read_text(encoding="utf-8") == "mine"


def test_a_failed_write_is_reported(
    cli: Cli, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(path: Path, data: bytes) -> None:
        raise CodapactError("--save: cannot write it: disk full")

    monkeypatch.setattr("codapact.runtime.cli.write_new", fail)
    code, out, err = cli("--save", str(tmp_path / "x"), "create-export")
    assert code == 2 and out == "" and "disk full; the request was already sent" in err


def test_dry_run_saves_nothing(cli: Cli, tmp_path: Path) -> None:
    code, out, _ = cli("--dry-run", "--save", str(tmp_path / "x"), "get-image")
    assert code == 0 and json.loads(out)["method"] == "GET"
    assert cli.paths == [] and not (tmp_path / "x").exists()


def test_an_api_parameter_named_save_keeps_its_flag(cli: Cli, tmp_path: Path) -> None:
    target = tmp_path / "drafts.json"
    assert cli("--save", str(target), "list-drafts", "--save", "yes")[0] == 0
    assert cli.paths == ["/drafts?save=yes"] and target.exists()


def test_help_and_describe_say_how_to_download(cli: Cli) -> None:
    assert "Returns a file: download it with" in cli("get-image", "--help")[1]
    assert "Returns a file" not in cli("list-items", "--help")[1]
    assert json.loads(cli("describe", "get-image")[1])["returns_file"] is True
    assert "returns_file" not in json.loads(cli("describe", "list-items")[1])
    assert "--save FILE downloads them" in cli("describe")[1]


def test_an_extension_with_its_own_save_keeps_it(
    generated: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Saves:
        def add_options(self, group: argparse._ArgumentGroup, hidden: bool) -> None:
            del hidden
            group.add_argument("--save", default=argparse.SUPPRESS)

    monkeypatch.setattr("codapact.runtime.cli.load_extension", lambda spec, runtime: Saves())
    runtime = dataclasses.replace(generated.RUNTIME, extensions=("own:factory",))
    args = runtime.parse(runtime.parser(), ["--save", "x"])
    assert args.save == "x" and not hasattr(args, "save_to")


def test_write_new_never_replaces_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "x"
    path.write_bytes(b"old")
    with pytest.raises(CodapactError, match="already exists"):
        saving.write_new(path, b"new")
    assert path.read_bytes() == b"old"
    with pytest.raises(CodapactError, match="cannot create"):
        saving.write_new(tmp_path / "no" / "x", b"")

    class Broken:
        def __init__(self, error: BaseException) -> None:
            self.error = error

        def __enter__(self) -> Broken:
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def write(self, data: bytes) -> None:
            raise self.error

    for error, expected in (
        (OSError(28, "No space left"), CodapactError),
        (KeyboardInterrupt(), KeyboardInterrupt),
    ):
        partial = tmp_path / "partial"

        def opened(self: Path, mode: str, error: BaseException = error) -> Broken:
            self.touch()
            return Broken(error)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "open", opened)
            with pytest.raises(expected):
                saving.write_new(partial, b"data")
        assert not partial.exists()


def test_the_generated_suite_reads_a_file_raw(generated: Any, tmp_path: Path) -> None:
    suite = json.loads(
        next(Path(generated.__file__).parents[2].rglob("e2e.json")).read_text(encoding="utf-8")
    )
    files = {case["name"] for case in suite["smoke"] if case.get("file")}
    assert files == {"get-image", "get-note", "get-empty"}
    fake = Fake({"get-image": (0, "\ufffdPNG", "")}, {"ZOO_E2E_LIVE": "1"})
    fake.run(Case("smoke", "get-image", {"run": ["get-image"], "file": True}), tmp_path)
    assert fake.calls[0][0][:2] == ["--output", "raw"]
