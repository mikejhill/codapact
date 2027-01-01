"""Defects found by running a generated YNAB CLI against a real account on Windows."""

from __future__ import annotations

import argparse
import io
import json
import sys
from pathlib import Path
from typing import Any, override

import pytest

from codapact.core.errors import CodapactError, ResponseTooLargeError, TransportError
from codapact.core.net import HttpRequest, SafeHttpClient
from codapact.runtime import RuntimeClient, StaticAuth
from codapact.runtime import cli as cli_module
from codapact.runtime.cli import JSON_ESCAPE, CliRuntime, _utf8, render, select
from codapact.runtime.client import DEFAULT_MAX_RESPONSE_BYTES
from codapact.runtime.selftest import Suite
from tests.support import Petstore, petstore_api, serve

# ---------------------------------------------------------------- -o jsonl


def test_jsonl_prints_one_record_per_line_from_an_envelope() -> None:
    out = io.StringIO()
    envelope = {"data": {"transactions": [{"id": 1}, {"id": 2}], "server_knowledge": 9}}
    render(envelope, "jsonl", out)
    assert out.getvalue() == '{"id":1}\n{"id":2}\n'


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"data": {"user": {"id": "u"}}}, '{"id":"u"}\n'),
        ({"a": [1, 2], "b": 3}, '{"a":[1,2],"b":3}\n'),
        ({"a": [], "b": []}, '{"a":[],"b":[]}\n'),
        ([1, 2], "1\n2\n"),
        (7, "7\n"),
    ],
)
def test_jsonl_leaves_other_shapes_alone(value: Any, expected: str) -> None:
    out = io.StringIO()
    render(value, "jsonl", out)
    assert out.getvalue() == expected


# ---------------------------------------------------------------- response size limit


def _parse(runtime: CliRuntime, *argv: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    runtime.add_global_options(parser)
    return parser.parse_args(list(argv))


def test_response_limit_defaults_to_100_mb_and_is_configurable(tmp_path: Path) -> None:
    runtime = CliRuntime("hub", "HUB", environ={"XDG_CONFIG_HOME": str(tmp_path)})
    options, sources = runtime.resolve(_parse(runtime))
    assert options["max_response_bytes"] == DEFAULT_MAX_RESPONSE_BYTES == 100_000_000
    assert sources["max_response_bytes"] == "default"
    runtime = CliRuntime(
        "hub",
        "HUB",
        environ={"XDG_CONFIG_HOME": str(tmp_path), "HUB_MAX_RESPONSE_BYTES": "250000000"},
    )
    options, sources = runtime.resolve(_parse(runtime))
    assert options["max_response_bytes"] == 250_000_000
    assert sources["max_response_bytes"] == "env HUB_MAX_RESPONSE_BYTES"
    transport = runtime._client_options(_parse(runtime), io.StringIO())["transport"]
    assert isinstance(transport, SafeHttpClient) and transport.max_bytes == 250_000_000
    (tmp_path / "hub").mkdir()
    (tmp_path / "hub" / "config.json").write_text('{"max_response_bytes": 5}')
    runtime = CliRuntime("hub", "HUB", environ={"XDG_CONFIG_HOME": str(tmp_path)})
    assert runtime.resolve(_parse(runtime))[0]["max_response_bytes"] == 5


@pytest.mark.parametrize("value", ["lots", "0", "-1", "true"])
def test_response_limit_rejects_bad_values(tmp_path: Path, value: str) -> None:
    (tmp_path / "hub").mkdir()
    raw = value if value == "true" else f'"{value}"'
    (tmp_path / "hub" / "config.json").write_text(f'{{"max_response_bytes": {raw}}}')
    runtime = CliRuntime("hub", "HUB", environ={"XDG_CONFIG_HOME": str(tmp_path)})
    with pytest.raises(CodapactError, match="max_response_bytes must be"):
        runtime.resolve(_parse(runtime))


def test_too_large_response_names_the_limit_setting(tmp_path: Path) -> None:
    runtime = CliRuntime("hub", "HUB", environ={"XDG_CONFIG_HOME": str(tmp_path)})
    out, err = io.StringIO(), io.StringIO()

    def handler(_client: Any, _args: Any) -> Any:
        raise ResponseTooLargeError(10)

    code = runtime.run(_parse(runtime), lambda _o: None, handler, stdout=out, stderr=err)
    assert code == 4 and out.getvalue() == ""
    assert "response exceeds 10 bytes" in err.getvalue()
    assert "HUB_MAX_RESPONSE_BYTES" in err.getvalue() and "doctor" not in err.getvalue()


def test_transport_raises_a_typed_error_and_the_client_passes_the_limit() -> None:
    error = ResponseTooLargeError(8)
    assert isinstance(error, TransportError) and error.limit == 8
    with serve(Petstore()) as url:
        client = RuntimeClient(
            petstore_api(),
            base_url=url + "/v1",
            auth=StaticAuth({"token": "secret"}),
            allow_private=True,
            max_response_bytes=8,
        )
        with pytest.raises(ResponseTooLargeError, match="exceeds 8 bytes"):
            client.call("list_pets", {})
        with pytest.raises(ResponseTooLargeError):
            SafeHttpClient(allow_private=True, max_bytes=8).send(
                HttpRequest("GET", url + "/v1/pets", {})
            )


# ---------------------------------------------------------------- UTF-8 output


class _Stream:
    def __init__(self, encoding: str, tty: bool) -> None:
        self.encoding, self.tty = encoding, tty
        self.reconfigured: dict[str, str] | None = None

    def isatty(self) -> bool:
        return self.tty

    def reconfigure(self, **kwargs: str) -> None:
        self.reconfigured = kwargs


def test_pipes_get_utf8_whatever_the_locale(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    piped: Any = _Stream("cp1252", tty=False)
    assert _utf8(piped) is piped
    assert piped.reconfigured == {"encoding": "utf-8", "errors": "backslashreplace"}
    console: Any = _Stream("cp1252", tty=True)
    already: Any = _Stream("UTF-8", tty=False)
    _utf8(console), _utf8(already)
    assert already.reconfigured is None
    # a terminal keeps its code page but escapes what it cannot show (U+202F on cp1252)
    assert console.reconfigured == {"errors": JSON_ESCAPE}
    bom: Any = _Stream("utf-8-sig", tty=False)  # PYTHONIOENCODING=utf-8-sig: no BOM in pipes
    _utf8(bom)
    assert bom.reconfigured == {"encoding": "utf-8", "errors": "backslashreplace"}


def test_a_closed_stream_is_left_alone() -> None:
    closed: Any = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    closed.close()
    assert _utf8(closed) is closed


def test_a_windows_handle_with_a_code_page_gets_utf8(monkeypatch: pytest.MonkeyPatch) -> None:
    # real Windows consoles report UTF-8; a cp1252 "terminal" is a captured handle
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("PYTHONLEGACYWINDOWSSTDIO", raising=False)
    console: Any = _Stream("cp1252", tty=True)
    _utf8(console)
    assert console.reconfigured == {"encoding": "utf-8", "errors": "backslashreplace"}
    monkeypatch.setenv("PYTHONLEGACYWINDOWSSTDIO", "1")  # real consoles use their code page
    for console_handle, expected in (
        (True, {"errors": JSON_ESCAPE}),
        (False, {"encoding": "utf-8", "errors": "backslashreplace"}),  # still a capture
    ):
        monkeypatch.setattr(cli_module, "_windows_console", lambda stream, c=console_handle: c)
        legacy: Any = _Stream("cp1252", tty=True)
        _utf8(legacy)
        assert legacy.reconfigured == expected
    plain = io.StringIO()  # no real encoding to change: left alone
    assert _utf8(plain) is plain


class _Terminal(io.TextIOWrapper):
    @override
    def isatty(self) -> bool:
        return True


def test_a_narrow_terminal_still_gets_valid_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    value = {"hours": "9:00\u202fAM", "name": "caf\u00e9 \U0001f600"}
    for encoding in ("cp1252", "ascii"):
        raw = io.BytesIO()
        terminal = _utf8(_Terminal(raw, encoding=encoding, newline="\n"))
        print(json.dumps(value, ensure_ascii=False), file=terminal)
        terminal.flush()
        assert json.loads(raw.getvalue().decode(encoding)) == value
    piped = io.BytesIO()
    pipe = _utf8(io.TextIOWrapper(piped, encoding="cp1252"))
    print("9:00\u202fAM", file=pipe)
    pipe.flush()
    assert "\u202f".encode() in piped.getvalue()


def test_bundle_suite_decodes_cli_output_as_utf8(tmp_path: Path) -> None:
    package = tmp_path / "fakecli"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "__main__.py").write_text(
        'import sys\nsys.stdout.buffer.write(\'{"n": "caf\\u00e9 \\u201dq\\u201d"}\'.encode())\n'
        "sys.stdout.buffer.write(b'\\xff')\n"
    )
    suite = Suite({"program": "fake", "package": "fakecli", "prefix": "FAKE"}, {}, sys.executable)
    result = suite.invoke([], {"PYTHONPATH": str(tmp_path)})
    assert result.code == 0
    assert result.stdout.startswith('{"n": "café ”q”"}') and result.stdout.endswith("\ufffd")


# ---------------------------------------------------------------- --extract that matches nothing

_VALUE = {"data": {"items": [{"id": 1, "tags": ["a"]}, {"id": 2}], "plan": {"note": None}}}


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("data.items[].id", [1, 2]),
        ("data.items[].tags", [["a"], None]),  # some elements lack it: still a match
        ("data.items[].tags[]", ["a"]),
        ("data.plan.note", None),  # present but null is a match
        ("data.items[-1].id", 2),
    ],
)
def test_strict_query_keeps_real_matches(query: str, expected: Any) -> None:
    assert select(_VALUE, query, strict=True) == expected


@pytest.mark.parametrize(
    ("query", "message"),
    [
        ("data.nonexistent", "at 'data.nonexistent'; available keys: items, plan"),
        ("data.missing.x", "at 'data.missing'; available keys"),
        ("data.items.id", "that is a list of 2, index it with [N] or []"),
        ("data.items[5].id", "at 'data.items[5]'; that is a list of 2"),
        ("data.items[].nokey", "available keys: id, tags"),
        ("data.plan[]", "at 'data.plan[]'; available keys: note"),
        ("length(data.items)", "not JMESPath"),
        ("7.x", "matched nothing at '7'"),
        ("data.items[0].id.x", "at 'data.items[0].id.x'"),  # a scalar has no keys
    ],
)
def test_strict_query_explains_a_path_that_matches_nothing(query: str, message: str) -> None:
    with pytest.raises(CodapactError, match="matched nothing") as caught:
        select(_VALUE, query, strict=True)
    assert message in str(caught.value)
    lenient = select(_VALUE, query)  # --fields stays lenient
    assert lenient is None or not any(lenient)


def test_many_keys_are_truncated() -> None:
    wide = {f"k{n}": n for n in range(20)}
    with pytest.raises(CodapactError, match=r"k11, \.\.\. \(20 keys\)"):
        select(wide, "nope", strict=True)


def test_cli_query_that_matches_nothing_fails_with_a_usage_error(tmp_path: Path) -> None:
    runtime = CliRuntime("hub", "HUB", environ={"XDG_CONFIG_HOME": str(tmp_path)})
    out, err = io.StringIO(), io.StringIO()
    args = _parse(runtime, "--extract", "data.nonexistent")
    code = runtime.run(args, lambda _o: None, lambda _c, _a: _VALUE, stdout=out, stderr=err)
    assert code == 2 and out.getvalue() == ""
    assert "matched nothing at 'data.nonexistent'" in err.getvalue()
    out = io.StringIO()
    args = _parse(runtime, "--extract", "data.items[].id", "-o", "json")
    assert runtime.run(args, lambda _o: None, lambda _c, _a: _VALUE, stdout=out, stderr=err) == 0
    assert out.getvalue() == "[1,2]\n"  # compact: StringIO is not a terminal
