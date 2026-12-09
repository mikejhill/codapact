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
    HttpBinding,
    HttpParam,
    Operation,
    OperationKind,
    Param,
    ParamLocation,
)
from codapact.model.types import Alias, ListOf, Nullable, Primitive, Ref, ScalarKind
from codapact.plugins.protocol import GenerationRequest
from codapact.runtime.abstractions import CallContext
from codapact.runtime.cli import CliRuntime, Trace, _mask_params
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
        "set TRIPS_ACCOUNT_EMAIL, TRIPS_ACCOUNT_PASSWORD or run trips auth login --scheme account"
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
    assert chain.hint(ACCOUNT) == "set TRIPS_ACCOUNT_EMAIL or run trips auth login --scheme account"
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


def _trips(kind: Any, cursor: Any = None) -> Api:
    """``get_trip`` reads ``/trips/{key}/days?view=&cursor=``; key and cursor may be secret."""
    params = (
        Param("key", kind),
        Param("view", Primitive(ScalarKind.STRING), required=False),
        Param("cursor", cursor or Primitive(ScalarKind.STRING), required=False),
    )
    binding = HttpBinding(
        "GET",
        "/trips/{trip-key}/days",
        (
            HttpParam("key", ParamLocation.PATH, "trip-key"),
            HttpParam("view", ParamLocation.QUERY, "view"),
            HttpParam("cursor", ParamLocation.QUERY, "cursor"),
        ),
        (),
    )
    get = Operation("get_trip", OperationKind.QUERY, params, None, bindings=(binding,))
    secret = Alias("Secret", Primitive(ScalarKind.STRING, "password"))
    return Api("Trips", "1", (get,), types=(secret,))


SECRET = Primitive(ScalarKind.STRING, "password")


@pytest.mark.parametrize("kind", [SECRET, Nullable(SECRET), Ref("Secret")])
def test_traces_hide_parameters_marked_format_password(kind: Any) -> None:
    api = _trips(kind, cursor=kind)
    sensitive = CliRuntime("trips", "TRIPS", environ={}, model=lambda: api)._sensitive_params()
    assert sensitive == {"get_trip": frozenset({"key", "cursor"})}
    stream = io.StringIO()
    trace = Trace(stream, (), sensitive)
    context = CallContext(api.operations[0])
    for url in (  # every page: the cursor changes per request
        "https://trips.test/api/trips/EDITKEY/days?view=full&cursor=c1",
        "https://trips.test/api/trips/EDITKEY/days?cursor=c%202&view=full",
    ):
        trace(HttpRequest("GET", url), context, lambda r: HttpResponse(200, {}, b"{}"))
    lines = stream.getvalue().splitlines()
    assert lines[0] == "> GET https://trips.test/api/trips/***/days?view=full&cursor=***"
    assert lines[2] == "> GET https://trips.test/api/trips/***/days?cursor=***&view=full"


def test_masking_leaves_other_requests_alone() -> None:
    api = _trips(SECRET)
    operation = api.operations[0]
    sensitive = {"get_trip": frozenset({"key"})}
    other = "https://trips.test/elsewhere/x?view=1"  # the template does not match
    assert _mask_params(other, operation, sensitive) == other
    empty = "https://trips.test/trips//days?cursor="
    assert _mask_params(empty, operation, {"get_trip": frozenset({"key", "cursor"})}) == empty
    assert _mask_params("https://t/trips/k/days", operation, {}) == "https://t/trips/k/days"
    unbound = Operation("x", OperationKind.QUERY, (), None)
    assert _mask_params("https://t/x", unbound, {"x": frozenset({"k"})}) == "https://t/x"
    assert CliRuntime("trips", "TRIPS", environ={})._sensitive_params() == {}


def test_a_shared_segment_is_masked_whole_and_lists_of_secrets_count() -> None:
    files = Operation(
        "get_file",
        OperationKind.QUERY,
        (
            Param("name", Primitive(ScalarKind.STRING)),
            Param("key", SECRET),
            Param("tokens", ListOf(Ref("Secret")), required=False),
        ),
        None,
        bindings=(
            HttpBinding(
                "GET",
                "/files/{name}.{key}/raw-{key}",
                (
                    HttpParam("name", ParamLocation.PATH, "name"),
                    HttpParam("key", ParamLocation.PATH, "key"),
                    HttpParam("tokens", ParamLocation.QUERY, "t"),
                ),
                (),
            ),
        ),
    )
    api = Api("F", "1", (files,), types=(Alias("Secret", SECRET),))
    sensitive = CliRuntime("f", "F", environ={}, model=lambda: api)._sensitive_params()
    assert sensitive == {"get_file": frozenset({"key", "tokens"})}
    url = "https://f.test/v1/files/report.a.b/raw-a.b?t=s1&t=s2&x=1"
    assert _mask_params(url, files, sensitive) == (
        "https://f.test/v1/files/***/raw-***?t=***&t=***&x=1"
    )
    short = "https://f.test/files"
    assert _mask_params(short, files, sensitive) == short


def test_browser_variables_only_when_login_uses_the_browser() -> None:
    both = {"account": {"fields": {"email": {}}, "browser": SIGN_IN}}
    found = CliRuntime("trips", "TRIPS", environ={}, auth_config=both)._environment(API)
    assert "TRIPS_BROWSER" not in found and "TRIPS_SIGNIN_FLOW" not in found
