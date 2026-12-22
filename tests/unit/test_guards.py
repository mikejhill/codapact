"""Guard rails: every defensive check rejects bad input with a precise, typed error.

Each check here is a promise in docs/architecture.md (explicit failures, no silent
mishandling). They are cheap to break by accident and rarely hit by the happy-path
tests, so each gets a direct test.
"""

from __future__ import annotations

import dataclasses
import json
import socket
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest

from codapact.core import net, structured
from codapact.core.errors import ConfigError, ContractError, TransportError
from codapact.core.net import HttpRequest, HttpResponse, SafeHttpClient
from codapact.model.api import (
    Api,
    CursorPagination,
    GraphQLBinding,
    HttpBinding,
    HttpParam,
    Operation,
    OperationKind,
    Param,
    ParamLocation,
)
from codapact.model.api import HttpResponse as BoundResponse
from codapact.model.types import Enum, EnumValue, Field, Primitive, Record, Ref, ScalarKind, Union
from codapact.model.validate import validate
from codapact.pipeline.config import ProjectConfig
from codapact.sources import loader
from codapact.sources.loader import Fetcher, SourceDocument, parse_structured
from tests.support import Petstore, serve

S = Primitive(ScalarKind.STRING)


def codes(api: Api) -> list[str]:
    return [f"{d.code}:{d.message}" for d in validate(api)]


def http_op(name: str = "op", **changes: Any) -> Operation:
    binding = HttpBinding("GET", "/x", (), (BoundResponse("200", "result"),))
    base = Operation(name, OperationKind.QUERY, (), S, (), (binding,))
    return dataclasses.replace(base, **changes)


# ---------------------------------------------------------------- model validation


@pytest.mark.parametrize(
    ("types", "operations", "expected"),
    [
        ((Record("bad-name", ()),), (), "type names must be identifiers"),
        ((Record("R", (Field("bad-field", S),)),), (), "field names must be identifiers"),
        ((Enum("E", ()),), (), "enum has no values"),
        ((Enum("E", (EnumValue("a", "a"), EnumValue("a", "b"))),), (), "duplicate value of E"),
        ((Union("U", ()),), (), "union has no variants"),
        ((Record("R", (Field("a", Ref("Missing")),)),), (), "unknown type 'Missing'"),
        ((), (http_op("bad-op"),), "operation names must be identifiers"),
        ((), (http_op(bindings=()),), "operation has no protocol binding"),
        ((), (http_op(result=Ref("Nope")),), "unknown type 'Nope'"),
        (
            (),
            (http_op(params=(Param("p", S),)),),
            "HTTP binding must place every param exactly once",
        ),
        (
            (),
            (
                http_op(
                    params=(Param("a", S), Param("b", S)),
                    bindings=(
                        HttpBinding(
                            "POST",
                            "/x",
                            (
                                HttpParam("a", ParamLocation.BODY, "a"),
                                HttpParam("b", ParamLocation.BODY, "b"),
                            ),
                            (),
                        ),
                    ),
                ),
            ),
            "at most one body param",
        ),
        (
            (),
            (
                http_op(
                    bindings=(
                        HttpBinding("GET", "/x/{id}", (), (BoundResponse("404", "missing"),)),
                    )
                ),
            ),
            "path placeholders and path params differ",
        ),
        (
            (),
            (http_op(bindings=(HttpBinding("GET", "/x", (), (BoundResponse("404", "gone"),)),)),),
            "unknown outcome 'gone'",
        ),
        (
            (),
            (
                http_op(
                    params=(Param("v", S),),
                    bindings=(GraphQLBinding(OperationKind.QUERY, "query Q { x }", "Q", (), None),),
                ),
            ),
            "GraphQL binding must map every param once",
        ),
        (
            (),
            (http_op(pagination=CursorPagination("cursor", ("next",), ("items",))),),
            "pagination parameter 'cursor' is not a param",
        ),
    ],
)
def test_structural_validation(types, operations, expected: str) -> None:
    api = Api("t", "1", tuple(operations), tuple(types))
    assert any(expected in c for c in codes(api)), codes(api)


# ---------------------------------------------------------------- configuration


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"source": {"type": "openapi", "path": "x", "documents": "nope"}}, "documents"),
        ({"source": {"type": "openapi", "path": "x"}, "shape": {}}, "shape must be a list"),
        ({"targets": [{"name": "python", "output": "o", "bogus": 1}]}, "unknown keys"),
        ({"targets": [{"name": "python"}]}, "needs an 'output'"),
        ({"targets": [{"name": "python", "plugin": ["x"], "output": "o"}]}, "exactly one"),
        ({"targets": [{"plugin": [], "output": "o"}]}, "command list"),
        ({"targets": ["python"]}, "must be a mapping"),
        ({"targets": []}, "at least one target"),
        ({"source": "x"}, "source must be a mapping"),
        ({"surface": []}, "surface must be a mapping"),
        ({"version": 2}, "'version' must be 1"),
        ({"extra": True}, "unknown configuration keys"),
    ],
)
def test_config_rejections(data: dict[str, Any], message: str, tmp_path: Path) -> None:
    base: dict[str, Any] = {
        "version": 1,
        "source": {"type": "openapi", "path": "x"},
        "targets": [{"name": "python", "output": "o"}],
    }
    with pytest.raises(ConfigError, match=message):
        ProjectConfig.from_data({**base, **data}, base=tmp_path)


# ---------------------------------------------------------------- contract loading


def test_loader_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ContractError, match="not valid UTF-8"):
        _ = SourceDocument("x.yaml", b"\xff\xfe").text
    with pytest.raises(ContractError, match="cannot read file"):
        Fetcher().fetch("missing.yaml", base=tmp_path)
    big = tmp_path / "big.json"
    big.write_bytes(b"{}" + b" " * 64)
    monkeypatch.setattr(loader, "MAX_DOCUMENT_BYTES", 16)
    with pytest.raises(ContractError, match="exceeds 16 bytes"):
        Fetcher().fetch(str(big))
    deep: Any = "leaf"
    for _ in range(structured.MAX_DEPTH + 2):
        deep = {"k": deep}
    with pytest.raises(ContractError, match="too deep"):
        parse_structured(SourceDocument("deep.json", json.dumps(deep).encode()))


def test_remote_fetch_status_and_success() -> None:
    class Remote:
        def __init__(self, status: int) -> None:
            self.status = status

        def send(self, request: HttpRequest) -> HttpResponse:
            return HttpResponse(self.status, {}, b"openapi: 3.1.0\n")

    assert Fetcher(cast(SafeHttpClient, Remote(200))).fetch("https://x.test/a.yaml").content
    with pytest.raises(ContractError, match="HTTP 404"):
        Fetcher(cast(SafeHttpClient, Remote(404))).fetch("https://x.test/a.yaml")


# ---------------------------------------------------------------- network policy


def test_safe_http_client_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ConfigError, match="timeout"):
        SafeHttpClient(timeout=0)
    with pytest.raises(ConfigError, match="max_bytes"):
        SafeHttpClient(max_bytes=0)
    with pytest.raises(TransportError, match="plaintext HTTP"):
        SafeHttpClient().send(HttpRequest("GET", "http://example.com/", {}))

    def unresolvable(*_: object, **__: object) -> list[Any]:
        raise OSError("nope")

    monkeypatch.setattr(socket, "getaddrinfo", unresolvable)
    with pytest.raises(TransportError, match="cannot resolve"):
        SafeHttpClient().send(HttpRequest("GET", "https://example.invalid/", {}))
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_, **__: [])
    with pytest.raises(TransportError, match="cannot resolve"):
        SafeHttpClient().send(HttpRequest("GET", "https://example.invalid/", {}))
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_, **__: [(0, 0, 0, "", ("10.0.0.1", 443))])
    with pytest.raises(TransportError, match="private or reserved"):
        SafeHttpClient().send(HttpRequest("GET", "https://intranet.example/", {}))


def _resolve_to(monkeypatch: pytest.MonkeyPatch, *addresses: str) -> None:
    infos = [(0, 0, 0, "", (address, 0)) for address in addresses]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_, **__: infos)


def _fake_connect(
    monkeypatch: pytest.MonkeyPatch, connect: Callable[[str, float], socket.socket]
) -> list[str]:
    """Replace connecting with ``connect(address, timeout)``; return the addresses tried."""
    tried: list[str] = []

    def create_connection(address: tuple[str, int], timeout: float) -> socket.socket:
        tried.append(address[0])
        return connect(address[0], timeout)

    monkeypatch.setattr(socket, "create_connection", create_connection)
    return tried


def test_safe_http_client_tries_the_next_address(monkeypatch: pytest.MonkeyPatch) -> None:
    # A server on 127.0.0.1 only, behind a name that resolves to ::1 first.
    client = SafeHttpClient(allow_private=True, trust_env=False, timeout=20)
    with serve(lambda _: HttpResponse(200, {}, b"ok")) as url:
        port = int(url.rsplit(":", 1)[1])

        def connect(address: str, timeout: float) -> socket.socket:
            if address == "::1":
                raise ConnectionRefusedError
            sock = socket.socket()
            sock.settimeout(timeout / 2)
            sock.connect((address, port))
            return sock

        _resolve_to(monkeypatch, "::1", "127.0.0.1")
        tried = _fake_connect(monkeypatch, connect)
        timeouts: list[float | None] = []
        settimeout = socket.socket.settimeout

        def record(sock: socket.socket, value: float | None) -> None:
            timeouts.append(value)
            settimeout(sock, value)

        monkeypatch.setattr(socket.socket, "settimeout", record)
        response = client.send(HttpRequest("GET", f"http://localhost:{port}/", {}))
    assert response.body == b"ok"
    assert tried == ["::1", "127.0.0.1"]
    assert 20 in timeouts  # reading gets the full timeout, not what connecting left over


def test_safe_http_client_reports_when_every_address_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(address: str, timeout: float) -> socket.socket:
        raise ConnectionRefusedError

    _resolve_to(monkeypatch, "::1", "127.0.0.1")
    tried = _fake_connect(monkeypatch, refuse)
    client = SafeHttpClient(allow_private=True, trust_env=False)
    with pytest.raises(TransportError, match="ConnectionRefusedError"):
        client.send(HttpRequest("GET", "http://localhost:9/", {}))
    assert tried == ["::1", "127.0.0.1"]


def test_safe_http_client_connects_within_one_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [100.0]
    monkeypatch.setattr(net.time, "monotonic", lambda: now[0])
    given: list[float] = []

    def slow(address: str, timeout: float) -> socket.socket:
        given.append(timeout)
        now[0] += 6
        raise TimeoutError

    _resolve_to(monkeypatch, "10.0.0.1", "10.0.0.2", "10.0.0.3")
    tried = _fake_connect(monkeypatch, slow)
    client = SafeHttpClient(allow_private=True, trust_env=False, timeout=10)
    with pytest.raises(TransportError, match="TimeoutError"):
        client.send(HttpRequest("GET", "http://intranet.example/", {}))
    assert tried == ["10.0.0.1", "10.0.0.2"]
    assert given == [10, 4]


def test_safe_http_client_limits_and_redirects() -> None:
    def redirect(_: HttpRequest) -> HttpResponse:
        return HttpResponse(302, {"Location": "http://elsewhere/"}, b"")

    with serve(redirect) as url:
        # Returned, never followed: callers decide what a redirect means.
        response = SafeHttpClient(allow_private=True).send(HttpRequest("GET", url + "/", {}))
        assert response.status == 302 and response.header("location") == "http://elsewhere/"
    with serve(Petstore()) as url:
        client = SafeHttpClient(allow_private=True, max_bytes=8)
        with pytest.raises(TransportError, match="exceeds 8 bytes"):
            client.send(HttpRequest("GET", url + "/v1/pets", {"Authorization": "Bearer secret"}))
    with pytest.raises(TransportError, match="HTTP request failed"):
        # Nothing listens on the discard port of loopback.
        SafeHttpClient(allow_private=True, timeout=2).send(
            HttpRequest("GET", "http://127.0.0.1:9/", {})
        )
