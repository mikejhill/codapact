"""Findings from the Wanderlog coda: sign-in hints for browser and field schemes, isolation of
field variables in generated e2e suites, and capability parameters kept out of traces."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import pytest

from codapact.commands.derive import derive_commands
from codapact.core.net import HttpRequest, HttpResponse
from codapact.model.api import (
    Api,
    AuthKind,
    AuthScheme,
    Operation,
    OperationKind,
    Param,
    ParamLocation,
)
from codapact.model.types import Alias, Primitive, Ref, ScalarKind
from codapact.plugins.protocol import GenerationRequest
from codapact.runtime.abstractions import CallContext
from codapact.runtime.cli import CliRuntime, Trace
from codapact.runtime.credentials import cli_auth
from codapact.runtime.oauth import MemoryTokenStore
from codapact.runtime.selftest import Suite
from codapact.surface.derive import derive_surface
from codapact.targets.python.cli import PythonCliTarget, _auth_fields, _auth_help
from codapact.targets.python.e2e import render_suite
from codapact.targets.python.readme import Package, ReadmeSettings, render_readme
from tests.support import FakeTransport, json_response

COOKIE = AuthScheme("cookie", AuthKind.API_KEY, ParamLocation.COOKIE, "sid")
BROWSER = AuthScheme("browser", AuthKind.CUSTOM)
ACCOUNT = AuthScheme("account", AuthKind.CUSTOM)
SIGNED = AuthScheme("signed", AuthKind.CUSTOM)
API = Api("Trips", "1", (), auth_schemes=(COOKIE, BROWSER, ACCOUNT, SIGNED))
SIGN_IN = {"login_url": "https://trips.test/login", "cookies": ["sid"]}
CONFIGURED: dict[str, Any] = {
    "browser": {"browser": SIGN_IN},
    "cookie": {"browser": SIGN_IN},
    "account": {"fields": {"email": {}, "password": {"secret": True}}},
}
INFO = Package("codapact_trips", "codapact-trips", "codapact-trips", "TRIPS")


def _chain(plugin: str | None = None) -> Any:
    return cli_auth(
        API,
        program="trips",
        prefix="TRIPS",
        environ={},
        store=MemoryTokenStore(),
        http=FakeTransport(lambda r: json_response(200, {})),
        plugin=plugin,
        configured=CONFIGURED,
    )


# ---------------------------------------------------------------- README


def test_readme_names_the_sign_in_command_for_browser_schemes() -> None:
    settings = ReadmeSettings(
        pypi=True,
        auth_fields={"account": ("email", "password")},
        auth_browser=frozenset({"browser"}),
    )
    text = render_readme(API, INFO, settings, "1.0.0")
    assert (
        "- `browser`: `uvx codapact-trips auth login --scheme browser` (browser sign-in)"
    ) in text
    assert "TRIPS_BROWSER" not in text  # the browser-choice variable, not a credential
    assert "- `account`: `TRIPS_ACCOUNT_EMAIL`, `TRIPS_ACCOUNT_PASSWORD`\n" in text
    assert "- `signed`: `TRIPS_AUTH_PLUGIN`\n" in text
    baked = render_readme(API, INFO, ReadmeSettings(auth_plugin=True), "1.0.0")
    assert "- `signed`: the built-in auth plugin, if it supports this scheme\n" in baked


def test_readme_settings_read_browser_schemes_and_the_plugin() -> None:
    settings = ReadmeSettings.from_options(
        {"readme": {"auth_browser": ["browser"], "auth_plugin": True}}
    )
    assert settings.auth_browser == {"browser"} and settings.auth_plugin


# ---------------------------------------------------------------- describe


def test_describe_lists_login_for_browser_schemes_and_hides_a_baked_in_plugin() -> None:
    runtime = CliRuntime("trips", "TRIPS", environ={}, auth_config=CONFIGURED)
    schemes = {s["scheme"]: s for s in runtime._auth_summary(API)["schemes"]}
    assert schemes["browser"] == {
        "scheme": "browser",
        "kind": "custom",
        "login": "trips auth login --scheme browser",
        "sign_in": "browser",
    }
    assert schemes["cookie"]["sign_in"] == "browser"
    assert schemes["cookie"]["environment"] == ["TRIPS_COOKIE", "TRIPS_COOKIE_COMMAND"]
    assert schemes["account"]["environment"] == ["TRIPS_ACCOUNT_EMAIL", "TRIPS_ACCOUNT_PASSWORD"]
    assert schemes["account"]["login"] == "trips auth login --scheme account"
    assert schemes["signed"]["environment"] == ["TRIPS_AUTH_PLUGIN"]
    baked = CliRuntime("trips", "TRIPS", environ={}, auth_config=CONFIGURED, auth_plugin="p:f")
    signed = next(s for s in baked._auth_summary(API)["schemes"] if s["scheme"] == "signed")
    assert signed == {"scheme": "signed", "kind": "custom"}


def test_environment_lists_browser_settings() -> None:
    found = CliRuntime("trips", "TRIPS", environ={}, auth_config=CONFIGURED)._environment(API)
    assert "chrome, msedge or chromium" in found["TRIPS_BROWSER"]
    assert "TRIPS_SIGNIN_FLOW" in found
    plain = CliRuntime("trips", "TRIPS", environ={})._environment(API)
    assert "TRIPS_BROWSER" not in plain


# ---------------------------------------------------------------- doctor hints


def _plugin(monkeypatch: pytest.MonkeyPatch) -> str:
    import sys
    import types

    module = types.ModuleType("trips_plugin")
    setattr(module, "factory", lambda context: {})  # noqa: B010
    monkeypatch.setitem(sys.modules, "trips_plugin", module)
    return "trips_plugin:factory"


def test_hints_point_at_fields_and_the_browser_sign_in(monkeypatch: pytest.MonkeyPatch) -> None:
    chain = _chain(_plugin(monkeypatch))
    assert chain.hint(ACCOUNT) == (
        "set TRIPS_ACCOUNT_EMAIL, TRIPS_ACCOUNT_PASSWORD or run trips auth login --scheme "
        "account (for the auth plugin, if it supports account)"
    )
    assert chain.hint(BROWSER) == (
        "run trips auth login --scheme browser to sign in with a browser"
    )
    assert chain.hint(SIGNED) == "signed is a custom scheme: see the auth plugin's documentation"


def test_without_a_plugin_custom_schemes_still_need_one() -> None:
    chain = _chain()
    # fields are inputs for a plugin: without one, neither they nor auth login sign in
    assert chain.hint(ACCOUNT) == (
        "account is a custom scheme: set TRIPS_AUTH_PLUGIN "
        "(it reads TRIPS_ACCOUNT_EMAIL, TRIPS_ACCOUNT_PASSWORD)"
    )
    assert chain.hint(SIGNED) == "signed is a custom scheme: set TRIPS_AUTH_PLUGIN"
    assert chain.hint(BROWSER) == (
        "run trips auth login --scheme browser to sign in with a browser"
    )


def test_fields_win_over_browser_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    both = {"account": {"fields": {"email": {}}, "browser": SIGN_IN}}
    chain = cli_auth(
        API,
        program="trips",
        prefix="TRIPS",
        environ={},
        store=MemoryTokenStore(),
        http=FakeTransport(lambda r: json_response(200, {})),
        plugin=_plugin(monkeypatch),
        configured=both,
    )
    assert chain.hint(ACCOUNT) == (
        "set TRIPS_ACCOUNT_EMAIL or run trips auth login --scheme account "
        "(for the auth plugin, if it supports account)"
    )
    runtime = CliRuntime("trips", "TRIPS", environ={}, auth_config=both)
    account = next(s for s in runtime._auth_summary(API)["schemes"] if s["scheme"] == "account")
    assert "sign_in" not in account and account["login"] == "trips auth login --scheme account"


# ---------------------------------------------------------------- generated help


def _request(options: dict[str, Any]) -> GenerationRequest:
    surface = derive_surface(API)
    return GenerationRequest(
        api=API,
        surface=surface,
        commands=derive_commands(API, surface, program="trips"),
        options={"auth": CONFIGURED, **options},
    )


def test_generated_help_names_the_browser_sign_in_and_a_baked_in_plugin() -> None:
    plain = _auth_help(_request({}))
    assert "  browser: run 'trips auth login --scheme browser'" in plain
    assert "  signed: custom; set TRIPS_AUTH_PLUGIN=package.module:factory" in plain
    assert "(used by TRIPS_AUTH_PLUGIN)" in plain
    baked = _auth_help(_request({"auth_plugin": "p:f"}))
    assert "  signed: custom; the built-in auth plugin, if it supports it" in baked
    assert "(for the built-in auth plugin, if it supports it)" in baked
    assert "AUTH_PLUGIN" not in baked
    assert _auth_fields(_request({})) == {"account": ("email", "password")}


# ---------------------------------------------------------------- e2e isolation


def test_isolated_cases_clear_custom_field_variables() -> None:
    surface = derive_surface(API)
    tree = derive_commands(API, surface, program="trips")
    files = render_suite(API, surface, tree, "trips", None, fields={"account": ("email",)})
    suite = next(f for f in files if f.path == "tests/e2e.json")
    assert '"fields": [\n        "email"\n      ]' in suite.content
    data = {
        "suite_version": 2,
        "program": "trips",
        "package": "trips",
        "prefix": "TRIPS",
        "schemes": [{"name": "account", "kind": "custom", "fields": ["email", "login_token"]}],
    }
    environ = {"TRIPS_ACCOUNT_EMAIL": "e", "TRIPS_ACCOUNT_LOGIN_TOKEN": "t", "TRIPS_OUTPUT": "j"}
    isolated = Suite(data, environ).isolated(Path("/w"))
    assert "TRIPS_ACCOUNT_EMAIL" not in isolated and "TRIPS_ACCOUNT_LOGIN_TOKEN" not in isolated
    assert isolated["TRIPS_OUTPUT"] == "j"


def test_the_cli_target_passes_declared_fields_to_the_suite() -> None:
    files = PythonCliTarget().generate(_request({"package": "trips"})).files
    suite = next(f for f in files if f.path.endswith("tests/e2e.json"))
    assert '"fields"' in suite.content


# ---------------------------------------------------------------- traces

TRIPS_CONTRACT = """
openapi: 3.0.3
info: {title: Trips, version: "1"}
servers: [{url: "https://trips.test/api"}]
paths:
  /trips/{key}/:
    get:
      operationId: getTrip
      parameters:
        - {name: key, in: path, required: true, schema: {$ref: "#/components/schemas/Key"}}
        - name: tokens
          in: query
          schema: {type: array, items: {$ref: "#/components/schemas/Key"}}
        - name: account
          in: query
          style: deepObject
          explode: true
          schema: {$ref: "#/components/schemas/Account"}
        - name: either
          in: query
          style: deepObject
          explode: true
          schema: {oneOf: [{$ref: "#/components/schemas/Account"}, {type: integer}]}
        - name: extra
          in: query
          style: deepObject
          explode: true
          schema: {type: object, additionalProperties: {type: string, format: password}}
        - name: blob
          in: query
          schema: {$ref: "#/components/schemas/Account"}
        - {name: tree, in: query, schema: {$ref: "#/components/schemas/Tree"}}
        - {name: cursor, in: query, schema: {type: string, format: password, default: "c 0"}}
        - {name: view, in: query, schema: {type: string}}
      responses:
        "200": {description: ok, content: {application/json: {schema: {type: object}}}}
components:
  schemas:
    Key: {type: string, format: password}
    Account:
      type: object
      properties:
        user: {type: string}
        password: {type: string, format: password}
        nested: {type: object, properties: {pin: {type: string, format: password}}}
    Tree:
      type: object
      properties:
        secret: {type: string, format: password}
        child: {$ref: "#/components/schemas/Tree"}
"""


def _contract_api(tmp_path: Path) -> Api:
    from codapact.sources.base import SourceInput
    from codapact.sources.loader import Fetcher
    from codapact.sources.openapi import OpenApiSource

    path = tmp_path / "trips.yaml"
    path.write_text(TRIPS_CONTRACT)
    result = OpenApiSource().parse(SourceInput(Fetcher().fetch(str(path))))
    assert result.api is not None, [str(d) for d in result.diagnostics]
    return result.api


def _deep(depth: int) -> dict[str, Any]:
    tree: dict[str, Any] = {"secret": f"deep{depth}"}
    for level in range(depth - 1, 0, -1):
        tree = {"secret": f"deep{level}", "child": tree}
    return tree


def test_traces_never_print_password_values(tmp_path: Path) -> None:
    from codapact.runtime import RuntimeClient

    api = _contract_api(tmp_path)
    stream = io.StringIO()
    transport = FakeTransport(lambda r: json_response(200, {}))
    client = RuntimeClient(api, transport=transport, middleware=(Trace(stream, ("envsecret",)),))
    account = {"user": "mike", "password": 'a"pw\\1é', "nested": {"pin": "1234"}}
    client.call(
        api.operations[0].name,
        {
            "key": "EDIT.KEY",
            "tokens": ["t1", "t/2"],
            "account": account,
            "either": {"user": "u2", "password": "pw2"},
            "extra": {"x": "pw3"},
            "blob": account,
            "tree": _deep(20),
            "view": "envsecret",
        },
    )
    from codapact.model.api import HttpBinding as Bound
    from codapact.runtime.auth import AppliedAuth
    from codapact.runtime.protocols.http import _build

    operation = api.operations[0]
    binding = operation.binding(Bound)
    assert binding is not None
    built = _build("https://t", operation, binding, {"key": "k", "view": None}, AppliedAuth())
    assert "view" not in built.url  # an unset value stays out of the query
    sent = transport.requests[0].url
    assert "EDIT.KEY" in sent and "pw2" in sent  # the request itself is unchanged
    line = stream.getvalue().splitlines()[0]
    for secret in ("EDIT.KEY", "t1", "t%2F2", "pw", "1234", "c+0", "c%200", "envsecret", "deep"):
        assert secret not in line, line
    assert "/trips/***/" in line and "mike" in line and "u2" in line


def test_traces_of_custom_protocols_hide_path_and_query_when_secrets_may_travel() -> None:
    from codapact.runtime.codec import Codec
    from codapact.runtime.protocols.base import Exchange

    secret_op = Operation("x", OperationKind.QUERY, (Param("k", SECRET),), None)
    plain_op = Operation(
        "y", OperationKind.QUERY, (Param("k", Primitive(ScalarKind.STRING)),), None
    )
    api = Api("T", "1", (secret_op, plain_op))
    stream = io.StringIO()
    exchange = Exchange(
        api=api,
        codec=Codec(api),
        base_url="https://user:pw@t.test:8443/v1",
        transport=FakeTransport(lambda r: HttpResponse(200, {}, b"")),
        auth=None,
        middleware=(Trace(stream),),
        validate=False,
        user_agent="t",
    )
    exchange.send(secret_op, HttpRequest("GET", "https://user:pw@t.test:8443/v1/abc?k=abc"))
    exchange.send(plain_op, HttpRequest("GET", "https://t.test:8443/v1/abc?k=abc"))
    lines = stream.getvalue().splitlines()
    assert lines[0] == "> GET https://t.test:8443/***"  # no path, query or userinfo
    assert lines[2] == "> GET https://t.test:8443/v1/abc?k=abc"
    Trace(stream)(
        HttpRequest("GET", "https://t/z"),
        CallContext(plain_op),
        lambda r: HttpResponse(200, {}, b""),
    )
    assert stream.getvalue().splitlines()[4] == "> GET https://t/z"


def test_redaction_of_types_and_values() -> None:
    from codapact.model.types import Field, ListOf, MapOf, Record, Union, Variant
    from codapact.runtime.redact import has_secret, redact, redact_arguments

    record = Record("R", (Field("pw", SECRET, wire_name="p"),), additional=None)
    union = Union("U", (Variant(Ref("R")), Variant(Primitive(ScalarKind.INTEGER))))
    api = Api(
        "T",
        "1",
        (),
        types=(record, union, Alias("Loop", Ref("Loop")), Record("Open", (), additional=SECRET)),
    )
    assert has_secret(api, Ref("U")) and has_secret(api, MapOf(Ref("Open")))
    assert not has_secret(api, Ref("Loop")) and not has_secret(api, Ref("Missing"))
    assert redact(api, Ref("U"), {"p": "s", "q": "keep"}) == {"p": "***", "q": "keep"}
    assert redact(api, Ref("U"), 5) == 5
    assert redact(api, SECRET, "") == "" and redact(api, SECRET, None) is None
    assert redact(api, Ref("Missing"), "v") == "v"
    assert redact(api, MapOf(SECRET), {"a": "s"}) == {"a": "***"}
    assert redact(api, Ref("Open"), {"z": "s"}) == {"z": "***"}
    assert redact(api, Ref("R"), {"unknown": "s"}) == {"unknown": "s"}
    assert redact(api, ListOf(SECRET), "not a list") == "not a list"
    op = Operation("o", OperationKind.QUERY, (Param("k", SECRET),), None)
    assert redact_arguments(api, op, {"k": "s", "other": "v"}, {"k", "other"}) == {
        "k": "***",
        "other": "v",
    }
    assert redact_arguments(api, op, {"k": "s"}, ()) == {"k": "s"}


SECRET = Primitive(ScalarKind.STRING, "password")


def test_browser_variables_only_when_login_uses_the_browser() -> None:
    both = {"account": {"fields": {"email": {}}, "browser": SIGN_IN}}
    found = CliRuntime("trips", "TRIPS", environ={}, auth_config=both)._environment(API)
    assert "TRIPS_BROWSER" not in found and "TRIPS_SIGNIN_FLOW" not in found


def test_malformed_fields_settings_are_a_configuration_error() -> None:
    from codapact.core.errors import ConfigError

    with pytest.raises(ConfigError, match=r"auth\.account\.fields must map"):
        cli_auth(
            API,
            program="trips",
            prefix="TRIPS",
            environ={},
            store=MemoryTokenStore(),
            http=FakeTransport(lambda r: json_response(200, {})),
            configured={"account": {"fields": "email"}},
        )


def test_redaction_reads_wire_names_and_stays_linear_on_nested_unions() -> None:
    import time

    from codapact.model.types import Field, Record, Union, Variant
    from codapact.runtime.redact import redact

    clash = Record(
        "C",
        (
            Field("pw", SECRET, wire_name="x"),
            Field("x", Primitive(ScalarKind.STRING), wire_name="y"),
        ),
    )
    a = Record("A", (Field("n", Ref("U")), Field("s", SECRET)))
    b = Record("B", (Field("n", Ref("U")), Field("t", Primitive(ScalarKind.STRING))))
    union = Union("U", (Variant(Ref("A")), Variant(Ref("B"))))
    api = Api("T", "1", (), types=(clash, a, b, union))
    assert redact(api, Ref("C"), {"x": "secret", "y": "plain"}) == {"x": "***", "y": "plain"}
    value: Any = {"s": "leaf"}
    for _ in range(40):
        value = {"n": value, "s": "pw", "t": "keep"}
    started = time.monotonic()
    masked = redact(api, Ref("U"), value)
    assert time.monotonic() - started < 1
    assert masked["s"] == "***" and masked["t"] == "keep"


def test_masked_urls_keep_other_encoded_asterisks(tmp_path: Path) -> None:
    from codapact.runtime import RuntimeClient

    api = _contract_api(tmp_path)
    stream = io.StringIO()
    client = RuntimeClient(
        api,
        transport=FakeTransport(lambda r: json_response(200, {})),
        middleware=(Trace(stream),),
    )
    client.call(api.operations[0].name, {"key": "k", "view": "a*** b"})
    line = stream.getvalue().splitlines()[0]
    assert "view=a%2A%2A%2A+b" in line and "/trips/***/" in line


def test_dry_runs_show_password_values_masked(tmp_path: Path) -> None:
    from codapact.runtime import RuntimeClient
    from codapact.runtime.cli import DryRun, DryRunTransport, _show_masked_url

    api = _contract_api(tmp_path)
    client = RuntimeClient(api, transport=DryRunTransport(), middleware=(_show_masked_url,))
    with pytest.raises(DryRun) as caught:
        client.call(api.operations[0].name, {"key": "EDITKEY", "view": "v"})
    assert caught.value.describe()["url"] == "https://trips.test/api/trips/***/?cursor=***&view=v"
    plain = CallContext(Operation("x", OperationKind.QUERY, (), None))
    with pytest.raises(DryRun):
        _show_masked_url(HttpRequest("GET", "https://t/x"), plain, DryRunTransport().send)


def test_numbers_and_additional_readings_are_masked_too() -> None:
    from codapact.model.types import Field, Record, Union, Variant
    from codapact.runtime.redact import redact

    plain = Record("P", (Field("k", Primitive(ScalarKind.STRING)),))
    open_ = Record("O", (), additional=SECRET)
    api = Api(
        "T", "1", (), types=(plain, open_, Union("U", (Variant(Ref("P")), Variant(Ref("O")))))
    )
    assert redact(api, Ref("U"), {"k": "s"}) == {"k": "***"}
    assert redact(api, SECRET, 1234) == "***"


def test_a_rewritten_url_falls_back_to_the_origin(tmp_path: Path) -> None:
    from codapact.runtime import RuntimeClient

    api = _contract_api(tmp_path)
    stream = io.StringIO()

    def rewrite(request: HttpRequest, context: CallContext, call_next: Any) -> HttpResponse:
        url = request.url.replace("trips.test", "mirror.test")
        return call_next(HttpRequest(request.method, url, request.headers, request.body))

    client = RuntimeClient(
        api,
        transport=FakeTransport(lambda r: json_response(200, {})),
        middleware=(rewrite, Trace(stream)),
    )
    client.call(api.operations[0].name, {"key": "EDITKEY"})
    assert stream.getvalue().splitlines()[0] == "> GET https://trips.test/***"
