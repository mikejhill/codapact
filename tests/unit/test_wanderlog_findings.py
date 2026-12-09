"""Findings from the Wanderlog coda: sign-in hints for browser and field schemes, isolation of
field variables in generated e2e suites, and capability parameters kept out of traces."""

from __future__ import annotations

import argparse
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
from codapact.model.types import Nullable, Primitive, ScalarKind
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
    assert "- `signed`: built-in sign-in\n" in baked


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


def test_hints_point_at_fields_and_the_browser_sign_in_not_the_plugin_variable() -> None:
    chain = _chain()
    assert chain.hint(ACCOUNT) == (
        "set TRIPS_ACCOUNT_EMAIL, TRIPS_ACCOUNT_PASSWORD or run trips auth login --scheme account"
    )
    assert chain.hint(BROWSER) == (
        "run trips auth login --scheme browser to sign in with a browser"
    )
    assert chain.hint(SIGNED) == "signed is a custom scheme: set TRIPS_AUTH_PLUGIN"


def test_with_a_plugin_unserved_custom_schemes_point_at_its_docs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys
    import types

    module = types.ModuleType("trips_plugin")
    setattr(module, "factory", lambda context: {})  # noqa: B010
    monkeypatch.setitem(sys.modules, "trips_plugin", module)
    chain = _chain("trips_plugin:factory")
    assert chain.hint(SIGNED) == "signed is a custom scheme: see the auth plugin's documentation"
    assert "AUTH_PLUGIN" not in chain.hint(ACCOUNT)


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
    assert "  signed: signed in by the built-in auth plugin" in baked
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


def _key(kind: Any) -> Api:
    get = Operation(
        "get_trip",
        OperationKind.QUERY,
        (Param("key", kind), Param("view", Primitive(ScalarKind.STRING), required=False)),
        None,
    )
    return Api("Trips", "1", (get,))


@pytest.mark.parametrize(
    "kind",
    [
        Primitive(ScalarKind.STRING, "password"),
        Nullable(Primitive(ScalarKind.STRING, "password")),
    ],
)
def test_traces_hide_parameters_marked_format_password(kind: Any) -> None:
    api = _key(kind)
    runtime = CliRuntime("trips", "TRIPS", environ={}, model=lambda: api)
    args = argparse.Namespace(
        meta={"operation": "get_trip"},
        flags={"key": "--key", "view": "--view"},
        p_key="EDITKEY123",
        p_view="full",
    )
    secrets = runtime._sensitive_arguments(args)
    assert secrets == ("EDITKEY123",)
    stream = io.StringIO()
    trace = Trace(stream, secrets)
    request = HttpRequest("GET", "https://trips.test/api/tripPlans/EDITKEY123?view=full")
    trace(request, CallContext(api.operations[0]), lambda r: HttpResponse(200, {}, b"{}"))
    assert "/tripPlans/***?view=full" in stream.getvalue()


def test_sensitive_arguments_need_a_known_operation_and_a_value() -> None:
    api = _key(Primitive(ScalarKind.STRING, "password"))
    runtime = CliRuntime("trips", "TRIPS", environ={}, model=lambda: api)
    flags = {"key": "--key"}
    for args in (
        argparse.Namespace(),
        argparse.Namespace(meta={"operation": "other"}, flags=flags),
        argparse.Namespace(meta={"operation": "get_trip"}, flags=flags, p_key=None),
    ):
        assert runtime._sensitive_arguments(args) == ()
    no_model = CliRuntime("trips", "TRIPS", environ={})
    args = argparse.Namespace(meta={"operation": "get_trip"}, flags=flags, p_key="k")
    assert no_model._sensitive_arguments(args) == ()
    plain = _key(Primitive(ScalarKind.STRING))
    assert CliRuntime("t", "T", environ={}, model=lambda: plain)._sensitive_arguments(args) == ()
