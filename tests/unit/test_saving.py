"""``--save FILE`` and results that are files: every byte arrives, or the command fails."""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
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
        "/photo": {
            "get": {
                "operationId": "getPhoto",
                "responses": {
                    **_returns("image/png", {"type": "string", "format": "binary"}),
                    "404": {"description": "no", "content": {"application/xml": {}}},
                },
            }
        },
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


def test_a_response_declared_only_as_an_image_downloads(
    cli: Cli, tmp_path: Path, generated: Any
) -> None:
    target = tmp_path / "photo.png"
    assert cli("get-photo", "--save", str(target))[0] == 0
    assert target.read_bytes() == PNG
    assert json.loads(cli("describe", "get-photo")[1])["returns_file"] is True
    reply = HttpResponse(404, {"Content-Type": "application/xml"}, b"<Code>NoSuchKey</Code>")
    with serve(lambda _: reply) as url:
        code, _, err = Cli(generated, url, [])("get-photo", "--save", str(tmp_path / "other"))
    assert code == 1 and "NoSuchKey" in err and not (tmp_path / "other").exists()


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (("get-empty",), b""),
        (("get-report",), b"a,b\r\n1,2\r\n"),
        (("list-items",), b'[{"id":1},{"id":2}]\n'),
        (("-o", "jsonl", "list-items"), b'{"id":1}\n{"id":2}\n'),
        (("--extract", "[0].id", "list-items"), b"1\n"),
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
        (str(tmp_path / "new") + "/", "names a folder"),
        (str(tmp_path / ("n" * 300)), "cannot create"),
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


LATIN = b"caf\xe9,\r\n"


def _answers(module: Any, kind: str, body: bytes, *argv: str) -> tuple[int, str, str]:
    with serve(lambda _: HttpResponse(200, {"Content-Type": kind}, body)) as url:
        return Cli(module, url, [])(*argv)


def test_text_in_another_encoding_prints_right_and_saves_as_sent(
    generated: Any, tmp_path: Path
) -> None:
    for number, (charset, body) in enumerate(
        (("ISO-8859-1", LATIN), ('"utf-16"', "café,\r\n".encode("utf-16")))
    ):
        kind = f"text/csv; charset={charset}"
        for fmt in ("json", "yaml"):
            code, out, _ = _answers(generated, kind, body, "-o", fmt, "get-report")
            assert code == 0 and "café," in out
        target = tmp_path / str(number)
        assert _answers(generated, kind, body, "get-report", "--save", str(target))[0] == 0
        assert target.read_bytes() == body


@pytest.mark.parametrize("kind", ["text/csv", "text/csv; charset=nonsense", "application/json"])
def test_text_in_an_unknown_encoding_is_treated_as_a_file(
    generated: Any, tmp_path: Path, kind: str
) -> None:
    body = b'"caf\xe9"' if "json" in kind else LATIN
    code, out, err = _answers(generated, kind, body, "get-report")
    assert code == 2 and out == "" and "--save FILE get-report" in err
    target = tmp_path / "r.csv"
    assert _answers(generated, kind, body, "get-report", "--save", str(target))[0] == 0
    assert target.read_bytes() == body


def test_utf8_text_wins_over_a_wrong_charset(generated: Any) -> None:
    body = "café".encode()
    out = _answers(generated, "text/csv; charset=iso-8859-1", body, "get-report")[1]
    assert json.loads(out) == "café"


def test_a_windows_reserved_name_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("os.path.isreserved", lambda name: ":" in name, raising=False)
    with pytest.raises(CodapactError, match="not a valid file name"):
        saving.check_destination(str(tmp_path / "a.txt:b"))
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS alternate data streams")
def test_a_stream_of_a_one_letter_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(CodapactError, match="not a valid file name"):
        saving.check_destination(str(tmp_path / "x") + ":hidden")


def test_a_folder_that_denies_deletion_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def deny(self: Path) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "unlink", deny)
    with pytest.raises(CodapactError, match="cannot be removed: Permission denied"):
        saving.check_destination(str(tmp_path / "x"))


def test_a_lone_surrogate_is_saved_as_a_json_escape(generated: Any, tmp_path: Path) -> None:
    target = tmp_path / "x"
    body = b'[{"name":"\\ud800"}]'
    code, _, _ = _answers(generated, "application/json", body, "list-items", "--save", str(target))
    assert code == 0 and target.read_bytes() == body + b"\n"


def test_built_in_commands_refuse_save(cli: Cli, tmp_path: Path) -> None:
    code, out, err = cli("describe", "get-image", "--save", str(tmp_path / "x"))
    assert code == 2 and out == "" and "--save does not apply to describe" in err


def test_a_bad_json_style_fails_before_the_request(cli: Cli, tmp_path: Path) -> None:
    argv = ("--allow-private", "--base-url", cli.url, "create-export")
    env = {f"{cli.module.RUNTIME.env_prefix}_JSON_STYLE": "odd"}
    code, _, err = _run(cli.module, *argv, "--save", str(tmp_path / "x"), env=env)
    assert code == 2 and "json style must be" in err and cli.paths == []


def test_a_bytearray_is_bytes(generated: Any, tmp_path: Path) -> None:
    runtime = dataclasses.replace(generated.RUNTIME, environ={"XDG_CONFIG_HOME": "/nonexistent"})
    args = argparse.Namespace(**{saving.SAVE_DEST: str(tmp_path / "x")})
    code = runtime.run(args, lambda options: None, lambda client, args: bytearray(PNG))
    assert code == 0 and (tmp_path / "x").read_bytes() == PNG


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
    assert args.save == "x" and not hasattr(args, saving.SAVE_DEST)
    assert not runtime.saves_files() and generated.RUNTIME.saves_files()
    assert "-o raw COMMAND ... > FILE" in runtime.command_epilog([], returns_file=True)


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
    assert files == {"get-image", "get-photo", "get-note", "get-empty"}
    fake = Fake({"get-image": (0, "\ufffdPNG", "")}, {"ZOO_E2E_LIVE": "1"})
    fake.run(Case("smoke", "get-image", {"run": ["get-image"], "file": True}), tmp_path)
    assert fake.calls[0][0][:2] == ["--output", "raw"]
