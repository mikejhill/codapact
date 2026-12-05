"""HTTP adapter placement, outcome mapping, and CLI runtime edge cases."""

from __future__ import annotations

import argparse
import io
import json

import pytest

from codapact.core.errors import CodapactError
from codapact.core.net import HttpResponse as Wire
from codapact.model.api import (
    Api,
    ErrorCase,
    HttpBinding,
    HttpParam,
    HttpResponse,
    Operation,
    OperationKind,
    Param,
    ParamLocation,
)
from codapact.model.types import ListOf, Primitive, ScalarKind
from codapact.runtime import ApiError, RuntimeClient, ValidationError
from codapact.runtime.cli import CliRuntime, integer, json_value, number, render
from tests.support import FakeTransport, json_response

S = Primitive(ScalarKind.STRING)
LIST = ListOf(S)


def api() -> Api:
    params = (
        Param("tags", LIST, required=False),
        Param("ids", LIST, required=False),
        Param("flag", Primitive(ScalarKind.BOOLEAN), required=False),
        Param("trace", S, required=False),
        Param("session", S, required=False),
        Param("langs", LIST, required=False),
    )
    binding = HttpBinding(
        "GET",
        "/things",
        (
            HttpParam("tags", ParamLocation.QUERY, "tag"),
            HttpParam("ids", ParamLocation.QUERY, "ids", explode=False),
            HttpParam("flag", ParamLocation.QUERY, "flag"),
            HttpParam("trace", ParamLocation.HEADER, "X-Trace"),
            HttpParam("session", ParamLocation.COOKIE, "sid"),
            HttpParam("langs", ParamLocation.HEADER, "Accept-Language"),
        ),
        (
            HttpResponse("200", "result", "text/plain"),
            HttpResponse("4XX", "bad_request"),
            HttpResponse("default", "result", "application/octet-stream"),
        ),
    )
    operation = Operation(
        "list_things",
        OperationKind.QUERY,
        params,
        S,
        (ErrorCase("bad_request", S),),
        (binding,),
    )
    plain = Operation(
        "ping", OperationKind.QUERY, (), None, (), (HttpBinding("GET", "/ping", (), ()),)
    )
    return Api("t", "1", (operation, plain))


def client(handler) -> tuple[RuntimeClient, FakeTransport]:
    transport = FakeTransport(handler)
    return RuntimeClient(api(), base_url="https://x.test", transport=transport), transport


def test_param_placement() -> None:
    c, transport = client(lambda r: Wire(200, {"Content-Type": "text/plain"}, b"ok"))
    result = c.call(
        "list_things",
        {"tags": ["a", "b"], "ids": ["1", "2"], "flag": True, "trace": "t", "session": "s"},
    )
    assert result == "ok"
    request = transport.requests[0]
    assert request.url == "https://x.test/things?tag=a&tag=b&ids=1%2C2&flag=true"
    assert request.headers["X-Trace"] == "t"
    assert request.headers["Cookie"] == "sid=s"


def test_header_control_characters_rejected() -> None:
    c, transport = client(lambda r: Wire(200, {}, b""))
    # A ValidationError (CLI exit 2) naming the parameter, not a bare ValueError traceback.
    with pytest.raises(ValidationError, match=r"list_things\.trace: .*control") as caught:
        c.call("list_things", {"trace": "a\nb"})
    assert caught.value.path == "list_things.trace"
    assert transport.requests == []


@pytest.mark.parametrize("value", ["s; admin=1", "a b", 'a"b', "a,b", "a\\b"])
def test_cookie_values_cannot_inject_cookies(value: str) -> None:
    c, transport = client(lambda r: Wire(200, {}, b""))
    with pytest.raises(ValidationError, match="list_things.session: cookie"):
        c.call("list_things", {"session": value})
    assert transport.requests == []


def test_header_arrays_use_simple_style() -> None:
    c, transport = client(lambda r: Wire(200, {"Content-Type": "text/plain"}, b"ok"))
    c.call("list_things", {"langs": ["en", "fr"]})
    assert transport.requests[0].headers["Accept-Language"] == "en,fr"


def test_outcomes() -> None:
    c, _ = client(lambda r: json_response(404, "missing"))
    with pytest.raises(ApiError) as caught:
        c.call("list_things", {})
    assert (caught.value.status, caught.value.error, caught.value.payload) == (
        404,
        "bad_request",
        "missing",
    )
    c, _ = client(lambda r: Wire(500, {}, b"not json"))
    with pytest.raises(ApiError) as caught:
        c.call("list_things", {})
    assert caught.value.payload == "not json"  # shown as text: the server's only reason
    c, _ = client(lambda r: Wire(201, {}, b"\x00\x01"))
    assert c.call("list_things", {}) == b"\x00\x01"
    c, _ = client(lambda r: Wire(204, {}, b""))
    assert c.call("ping", {}) is None
    c, _ = client(lambda r: json_response(200, {"a": 1}))
    assert c.call("ping", {}) == {"a": 1}


def test_arg_parsers(tmp_path) -> None:
    target = tmp_path / "v.json"
    target.write_text('{"a": 1}')
    assert json_value(f"@{target}") == {"a": 1}
    with pytest.raises(argparse.ArgumentTypeError, match="cannot read"):
        json_value(f"@{tmp_path / 'missing'}")
    with pytest.raises(argparse.ArgumentTypeError, match="JSON"):
        json_value("{")
    with pytest.raises(argparse.ArgumentTypeError):
        integer("x")
    with pytest.raises(argparse.ArgumentTypeError):
        number("x")
    assert (integer("3"), number("1.5")) == (3, 1.5)


def namespace(**values) -> argparse.Namespace:
    defaults = {"base_url": None, "timeout": None, "config": None, "output": "json"}
    return argparse.Namespace(**{**defaults, **values})


def test_settings_file(tmp_path) -> None:
    folder = tmp_path / "p"
    folder.mkdir()
    (folder / "config.json").write_text(
        json.dumps({"base_url": "https://f.test", "timeout": 3, "allow_private": True})
    )
    runtime = CliRuntime("p", "P", {"XDG_CONFIG_HOME": str(tmp_path)})
    settings = runtime.settings(namespace())
    assert (settings["base_url"], settings["timeout"], settings["allow_private"]) == (
        "https://f.test",
        3,
        True,
    )
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"token": "x"}))
    with pytest.raises(CodapactError, match="allowed keys"):
        runtime.settings(namespace(config=str(bad)))
    with pytest.raises(CodapactError, match="cannot read"):
        runtime.settings(namespace(config=str(tmp_path / "none.json")))
    assert "base_url" not in CliRuntime("p", "P", {"XDG_CONFIG_HOME": "/nonexistent"}).settings(
        namespace()
    )


def test_run_error_mapping_and_render() -> None:
    runtime = CliRuntime("p", "P", {})
    err = io.StringIO()

    def fail(error):
        def handler(client, args):
            raise error

        return handler

    args = namespace(base_url="https://x.test")
    code = runtime.run(args, lambda o: None, fail(ApiError("op", 500, None, {"m": 1})), stderr=err)
    assert code == 1 and '"m": 1' in err.getvalue()
    assert runtime.run(args, lambda o: None, fail(CodapactError("bad")), stderr=err) == 2
    out = io.StringIO()
    assert runtime.run(args, lambda o: None, lambda c, a: iter([1, 2]), stdout=out) == 0
    assert json.loads(out.getvalue()) == [1, 2]
    out = io.StringIO()
    render("text", "raw", out)
    render(b"bytes", "json", out)
    render({"a": 1}, "yaml", out)
    render(None, "json", out)
    assert out.getvalue().startswith("text\n")
    assert "a: 1" in out.getvalue()


def test_error_bodies_outside_the_contract_are_kept_short() -> None:
    from codapact.runtime.protocols.http import ERROR_TEXT_LIMIT, _raw_error

    def body(data: bytes, kind: str = "text/plain") -> object:
        return _raw_error(Wire(400, {"Content-Type": kind}, data), "op")

    assert body(b'{"errorMessages": ["bad JQL"]}', "application/json") == {
        "errorMessages": ["bad JQL"]
    }
    assert body(b"x" * (ERROR_TEXT_LIMIT + 5)) == "x" * (ERROR_TEXT_LIMIT - 5) + "..."  # quotes fit
    assert body(b"  \n") is None


def test_error_bodies_outside_the_contract_hide_credentials() -> None:
    from codapact.runtime.protocols.http import ERROR_TEXT_LIMIT, _raw_error

    def body(data: bytes, kind: str = "text/plain") -> object:
        return _raw_error(Wire(400, {"Content-Type": kind}, data), "op")

    echoed = body(b"Authorization: Bearer abcdef123456 was refused; token=zzz9; ok")
    assert echoed == "Authorization: *** was refused; token=***; ok"
    assert body(
        b'{"headers": {"Cookie": "s=1"}, "why": "Basic dXNlcjpwYXNz"}', "application/json"
    ) == {
        "headers": {"Cookie": "***"},
        "why": "Basic ***",
    }
    big = body(b'{"reason": "' + b"x" * (ERROR_TEXT_LIMIT * 2) + b'"}', "application/json")
    assert isinstance(big, str) and len(json.dumps(big)) <= ERROR_TEXT_LIMIT
    quoted = body(json.dumps(["a"] * 400).encode(), "application/json")
    assert isinstance(quoted, str) and len(json.dumps(quoted)) <= ERROR_TEXT_LIMIT


def test_redaction_covers_every_cookie_and_shared_names() -> None:
    from codapact.runtime.protocols.http import _redact_text

    assert _redact_text("Cookie: theme=dark; sid=EXAMPLE\nnext") == "Cookie: ***\nnext"
    assert _redact_text("passwd=EXAMPLE session=abc") == "passwd=*** session=***"
    assert _redact_text("session_id=example; page=2") == "session_id=***; page=2"
    assert _redact_text("upstream: Cookie: theme=dark; sid=x") == "upstream: Cookie: ***"
    assert _redact_text("Cookie:\nreason: bad query") == "Cookie:\nreason: bad query"


def test_undeclared_json_errors_are_redacted_and_bounded() -> None:
    from codapact.runtime.protocols.http import ERROR_TEXT_LIMIT

    c, _ = client(lambda r: json_response(502, {"password": "p", "why": "x" * 50}))
    with pytest.raises(ApiError) as caught:
        c.call("list_things", {})
    assert caught.value.payload == {"password": "***", "why": "x" * 50}
    c, _ = client(lambda r: json_response(502, [0] * ERROR_TEXT_LIMIT))
    with pytest.raises(ApiError) as caught:
        c.call("list_things", {})
    assert isinstance(caught.value.payload, str)  # pretty-printed it would not fit
