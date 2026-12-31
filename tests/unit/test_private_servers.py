"""One approved private server at a time: the network policy, the saved list, and the CLI."""

from __future__ import annotations

import contextlib
import json
import socket
from collections.abc import Callable, Generator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from codapact.core.errors import ConfigError, PrivateAddressError, TransportError
from codapact.core.net import HttpRequest, HttpResponse, SafeHttpClient, is_public_literal
from codapact.model.api import Api, AuthKind
from codapact.runtime import Retry, RuntimeClient
from codapact.runtime.cli_tools import Check, Doctor
from codapact.runtime.credentials import AuthContext
from codapact.runtime.errors import AuthError, GraphQLResponseError
from codapact.runtime.trust import PrivateServers, parse_server
from tests.support import json_response, openapi, serve
from tests.unit.test_certificates import Cli, Site, me_api

NAS = "https://nas.lan:8443"
Resolver = Callable[..., None]


@pytest.fixture
def names(monkeypatch: pytest.MonkeyPatch) -> Resolver:
    """Decide what names resolve to: ``names(nas="192.168.1.5")`` is ``nas.lan``."""

    def resolve(**known: str) -> None:
        def getaddrinfo(host: str, port: int, **_: Any) -> list[Any]:
            found = known.get(host.removesuffix(".lan"))
            if found is None:
                raise OSError("unknown name")
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))
                for address in found.split()
            ]

        monkeypatch.setattr("codapact.core.net.socket.getaddrinfo", getaddrinfo)

    return resolve


class Reached(Exception):
    """The policy let the connection through."""


def permit(url: str, private: PrivateServers | None, **options: Any) -> None:
    """Apply the private-network policy to ``url`` without a connection."""

    def connect(*_: object) -> None:
        raise Reached

    client = SafeHttpClient(private=private, trust_env=False, **options)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("codapact.core.net._connect", connect)
        with contextlib.suppress(Reached):
            client.reach(url)


def allowing(*servers: str) -> PrivateServers:
    allowed = PrivateServers(None, ask=lambda _: pytest.fail("asked about an allowed server"))
    for server in servers:
        allowed.add(server)
    return allowed


# ------------------------------------------------------------ names


def test_servers_are_named_by_scheme_host_and_port() -> None:
    for text, server in {
        "nas.lan": "https://nas.lan:443",
        " NAS.lan:8443 ": NAS,
        "https://nas.lan:8443/api/v1": NAS,
        "http://nas.lan": "http://nas.lan:80",
        "https://[fd00::1]:8443": "https://[fd00::1]:8443",
    }.items():
        assert parse_server(text) == server
    for bad in ("", "ftp://nas.lan", "https://user@nas.lan", "a b"):
        with pytest.raises(ConfigError, match="is not a server's URL"):
            parse_server(bad)


def test_public_literals() -> None:
    assert is_public_literal("https://1.1.1.1") and is_public_literal("http://1.1.1.1:8080")
    for url in ("https://192.168.1.5", "https://localhost", "https://nas.lan", "http://[::1]"):
        assert not is_public_literal(url)


# ------------------------------------------------------------ network policy


def test_an_allowed_server_covers_exactly_itself(names: Resolver) -> None:
    names(nas="192.168.1.5", other="192.168.1.5")
    allowed = allowing(NAS)
    allowed.ask = None
    permit(NAS + "/api", allowed)
    for url in ("https://nas.lan", "https://other.lan:8443"):
        with pytest.raises(PrivateAddressError, match="private or reserved"):
            permit(url, allowed)


def test_https_permission_does_not_cover_plain_http(names: Resolver) -> None:
    names(nas="192.168.1.5")
    allowed = allowing(NAS)
    allowed.ask = None
    with pytest.raises(PrivateAddressError, match="plaintext HTTP") as caught:
        permit("http://nas.lan:8443", allowed)
    assert caught.value.plaintext and caught.value.server == "http://nas.lan:8443"
    permit("http://nas.lan:8443", allowing("http://nas.lan:8443"))


def test_an_allowed_server_keeps_its_permission_at_a_new_address(names: Resolver) -> None:
    allowed = allowing(NAS)
    for address in ("192.168.1.5", "10.0.0.9", "192.168.1.5 1.1.1.1"):
        names(nas=address)
        permit(NAS, allowed)


@pytest.mark.parametrize("address", ["1.1.1.1", "192.168.1.5 1.1.1.1"])
def test_plain_http_to_a_public_address_is_never_covered(names: Resolver, address: str) -> None:
    names(nas=address)
    with pytest.raises(TransportError, match="plaintext HTTP") as caught:
        permit("http://nas.lan", allowing("http://nas.lan:80"))
    assert not isinstance(caught.value, PrivateAddressError)


def test_the_question_names_each_address_once(names: Resolver) -> None:
    names(nas="192.168.1.5 192.168.1.5 10.0.0.9 1.1.1.1")
    asked: list[PrivateAddressError] = []
    servers = PrivateServers(None, ask=lambda p: bool(asked.append(p)) or True)
    permit(NAS, servers)
    permit(NAS, servers)
    assert [(p.server, p.addresses) for p in asked] == [(NAS, ("192.168.1.5", "10.0.0.9"))]
    assert not asked[0].plaintext


def test_a_declined_server_is_asked_about_once_per_run(names: Resolver) -> None:
    names(nas="192.168.1.5")
    asked: list[str] = []
    servers = PrivateServers(None, ask=lambda p: bool(asked.append(p.server)))
    for _ in range(2):
        with pytest.raises(PrivateAddressError):
            permit(NAS, servers)
    assert asked == [NAS] and servers.all() == {}


def test_through_a_proxy_only_literal_addresses_are_known(names: Resolver) -> None:
    names(proxy="203.0.113.9")
    proxy = {"proxy": "http://proxy.lan:3128"}
    nobody = PrivateServers(None)
    permit(NAS, nobody, **proxy)  # the proxy resolves it
    for url in ("https://192.168.1.5", "https://localhost", "https://api.localhost"):
        with pytest.raises(PrivateAddressError):
            permit(url, nobody, **proxy)
    permit("http://192.168.1.5", allowing("http://192.168.1.5:80"), **proxy)
    with pytest.raises(TransportError, match="plaintext HTTP"):
        permit("http://nas.lan", allowing("http://nas.lan:80"), **proxy)


def test_without_a_list_the_refusal_stays(names: Resolver) -> None:
    names(nas="192.168.1.5")
    with pytest.raises(PrivateAddressError, match="private or reserved"):
        permit(NAS, None)
    permit(NAS, None, allow_private=True)
    with pytest.raises(TransportError, match="plaintext HTTP"):
        SafeHttpClient().send(HttpRequest("GET", "http://nowhere.lan"))  # before any lookup


# ------------------------------------------------------------ the saved list


def test_the_list_is_saved_apart_from_certificates(tmp_path: Path) -> None:
    path = tmp_path / "acme" / "private_servers.json"
    PrivateServers(path).add(NAS)
    (entry,) = json.loads(path.read_text())["servers"].items()
    assert entry[0] == NAS and set(entry[1]) == {"accepted"}
    path.write_text(json.dumps({"servers": {"https://NAS.lan:8443/": {"accepted": "2026-01-01"}}}))
    servers = PrivateServers(path)
    servers.add(NAS)
    assert servers.all() == {NAS: "2026-01-01"}  # the first approval stays
    removed = [servers.remove(NAS), servers.remove(NAS)]
    assert removed == [True, False]
    path.write_text('{"servers": ["nas.lan"]}')
    with pytest.raises(ConfigError, match="is damaged"):
        servers.allows(NAS)


# ------------------------------------------------------------ command line


def answer(request: HttpRequest) -> HttpResponse:
    if request.url.endswith("/token"):
        return json_response(200, {"access_token": "issued", "token_type": "Bearer"})
    return json_response(200, {"name": "me"})


def token_api(url: str) -> Api:
    """``GET /me`` with a bearer token."""
    return openapi(
        {
            "openapi": "3.1.0",
            "info": {"title": "Me", "version": "1"},
            "servers": [{"url": url}],
            "components": {"securitySchemes": {"key": {"type": "http", "scheme": "bearer"}}},
            "security": [{"key": []}],
            "paths": {
                "/me": {
                    "get": {
                        "operationId": "getMe",
                        "responses": {
                            "200": {
                                "description": "me",
                                "content": {"application/json": {"schema": {"type": "object"}}},
                            }
                        },
                    }
                }
            },
        }
    ).api


@pytest.fixture
def url() -> Generator[str]:
    with serve(answer) as address:
        yield address


def acme(api: Api, config: Path) -> Cli:
    cli = Cli(api, config)
    del cli.env["ACME_ALLOW_PRIVATE"]
    return cli


@pytest.fixture
def cli(url: str, tmp_path: Path) -> Cli:
    return acme(me_api(url), tmp_path)


def saved(cli: Cli) -> set[str]:
    path = cli.known.with_name("private_servers.json")
    return set(json.loads(path.read_text())["servers"]) if path.exists() else set()


def test_first_use_is_allowed_once(cli: Cli, url: str) -> None:
    code, out, err = cli("me", answers="y\n")
    assert (code, json.loads(out), err) == (0, {"name": "me"}, "")
    assert f"{url} has a private address (127.0.0.1)" in cli.prompts
    assert "plain HTTP" in cli.prompts and "Connect to this server? [y/N]" in cli.prompts
    assert saved(cli) == {url} and not cli.known.exists()
    assert cli("me", answers="")[0] == 0 and cli.prompts == ""
    assert cli("me")[0] == 0


def test_an_explicit_no_switches_saved_servers_off(cli: Cli, url: str) -> None:
    off = {"ACME_ALLOW_PRIVATE": "0"}
    secure = url.replace("http:", "https:")
    for server in (url, secure):
        assert cli("trust", "allow-private", server)[0] == 0
    assert cli("me", answers="", env=off)[0] == 4 and cli.prompts == ""
    for server in (url, secure):
        code, _, err = cli("me", "--base-url", server, env=off)
        assert code == 4 and "ruled out by allow_private (env ACME_ALLOW_PRIVATE)" in err


def test_without_a_yes_the_error_names_the_command(cli: Cli, url: str) -> None:
    assert cli("me", answers="\n")[0] == 4
    code, _, err = cli("me")
    assert code == 4 and f"run acme trust allow-private {url}" in err
    assert cli.prompts == "" and saved(cli) == set()
    code, _, err = cli("me", "--read-only", answers="y\n")
    assert code == 4 and cli.prompts == ""
    code, _, err = cli("me", "--error-format", "json", answers="y\n")
    error = json.loads(err)["error"]
    assert (code, error["type"], cli.prompts) == (4, "transport", "")
    assert error["details"] == {"server": url, "addresses": ["127.0.0.1"]}
    assert cli("trust", "allow-private", url)[0] == 0
    assert cli("me")[0] == 0


def test_the_memory_store_names_the_variable(cli: Cli, url: str) -> None:
    env = {"ACME_CREDENTIAL_STORE": "memory"}
    code, _, err = cli("me", env=env)
    assert code == 4 and "ACME_ALLOW_PRIVATE=1" in err and "trust allow-private" not in err
    code, _, err = cli("trust", "allow-private", url, env=env)
    assert code == 2 and "are not saved" in err
    assert cli("me", answers="y\n", env=env)[0] == 0 and saved(cli) == set()


def test_trust_commands(cli: Cli) -> None:
    code, out, _ = cli("trust", "allow-private", NAS + "/api", "--dry-run")
    assert code == 0 and json.loads(out)["dry_run"] is True and saved(cli) == set()
    for server in (NAS, "http://nas.lan:8443", "http://pi.lan"):
        assert cli("trust", "allow-private", server)[0] == 0
    assert cli("trust", "add", "nas.lan:8443", "a" * 64)[0] == 0
    rows = json.loads(cli("trust", "list")[1])
    assert [(r["server"], r["kind"]) for r in rows] == [
        ("nas.lan:8443", "certificate"),
        ("http://nas.lan:8443", "private address"),
        ("http://pi.lan:80", "private address"),
        (NAS, "private address"),
    ]
    assert f"{NAS}  (private address accepted" in cli("trust", "list", "-o", "table")[1]
    for argv in (("--dry-run",), ()):
        code, out, _ = cli("trust", "remove", "nas.lan:8443", *argv)
        result = json.loads(out)
        assert code == 0 and result["removed"] and result["private_address"] == "no longer allowed"
    assert saved(cli) == {"http://pi.lan:80"}
    assert cli("trust", "remove", "https://pi.lan")[0] == 2
    assert cli("trust", "remove", "http://pi.lan")[0] == 0 and saved(cli) == set()
    code, _, err = cli("trust", "allow-private", "https://1.1.1.1")
    assert code == 2 and "is a public address" in err
    code, _, err = cli("trust", "allow-private", NAS, "--read-only")
    assert code == 2 and "read-only mode is on" in err and saved(cli) == set()


LOGIN = ("auth", "login", "--with-token")


@pytest.mark.parametrize("switch", [(), ("--allow-private",)])
def test_signing_in_asks_for_later_commands(
    url: str, tmp_path: Path, switch: tuple[str, ...]
) -> None:
    cli = acme(token_api(url), tmp_path)
    code, out, _ = cli(*LOGIN, *switch, answers="y\ntoken\n")
    assert code == 0 and "note" not in json.loads(out)
    assert "Connect to this server?" in cli.prompts and saved(cli) == {url}
    assert cli("me")[0] == 0  # as an agent runs it
    # The saved URL is offered first: Enter keeps it.
    assert cli(*LOGIN, *switch, answers="\ntoken\n")[0] == 0
    assert "Connect to this server?" not in cli.prompts


def test_signing_in_without_an_answer_says_what_is_left(url: str, tmp_path: Path) -> None:
    cli = acme(token_api(url), tmp_path)
    for switch in ((), ("--allow-private",), ("--new",)):
        code, out, _ = cli(*LOGIN, *switch, piped="token")
        note = json.loads(out)["note"]
        assert code == 0 and f"run acme trust allow-private {url}" in note
        assert ("not the default profile" in note) == (switch == ("--new",))
    code, out, _ = cli(*LOGIN, answers="\nn\ntoken\n")
    assert code == 0 and "later commands refuse" in json.loads(out)["note"]
    assert saved(cli) == set()
    code, out, _ = cli(*LOGIN, piped="token", env={"ACME_ALLOW_PRIVATE": "1"})
    assert code == 0 and "note" not in json.loads(out)


def test_signing_in_settles_everything_the_next_command_needs(tmp_path: Path) -> None:
    site = Site()
    with serve(site.answer, site.context) as url:
        site.url = url
        for switch in ((), ("--insecure",), ("--allow-private", "--insecure")):
            cli = acme(token_api(url), tmp_path / str(len(switch)))
            code, out, _ = cli(*LOGIN, *switch, answers="y\ny\ntoken\n")
            result = json.loads(out)
            assert code == 0 and "note" not in result
            assert (
                result["verified"] is True and result["check"] == "accepted by GET /me as name me"
            )
            assert "Connect to this server?" in cli.prompts
            assert "Trust this certificate?" in cli.prompts
            assert cli("me")[0] == 0  # as an agent runs it
        site.renew()
        code, out, _ = cli(*LOGIN, answers="\nreplace\ntoken\n")
        assert code == 0 and json.loads(out)["verified"] is True and cli("me")[0] == 0


def test_signing_in_without_a_terminal_names_every_step_left(tmp_path: Path) -> None:
    site = Site()
    with serve(site.answer, site.context) as url:
        cli = acme(token_api(url), tmp_path)
        code, out, _ = cli(*LOGIN, piped="token")
        result = json.loads(out)
        assert code == 0 and result["verified"] is False and "trust allow-private" in result["note"]
        code, out, _ = cli(*LOGIN, "--allow-private", piped="token")
        result = json.loads(out)
        assert code == 0 and result["verified"] is False and "is not trusted" in result["check"]
        assert "trust allow-private" in result["note"] and "trust add" in result["note"]
        code, out, _ = cli(*LOGIN, "--allow-private", "--insecure", piped="token")
        result = json.loads(out)
        assert code == 0 and result["verified"] is True and "trust add" in result["note"]
        assert saved(cli) == set() and not cli.known.exists()


def test_signing_in_with_a_wrong_token_fails(tmp_path: Path) -> None:
    def refuse(request: HttpRequest) -> HttpResponse:
        good = request.headers.get("Authorization") == "Bearer good"
        return json_response(200 if good else 401, {"name": "me"})

    with serve(refuse) as url:
        cli = acme(token_api(url), tmp_path)
        allowed = {"ACME_ALLOW_PRIVATE": "1"}
        code, out, err = cli(*LOGIN, piped="wrong", env=allowed)
        assert (code, out) == (3, "")
        assert "the login is saved, but it does not work: rejected by GET /me (HTTP 401)" in err
        assert "acme auth login --profile default" in err
        code, _, err = cli(*LOGIN, "--error-format", "json", piped="wrong", env=allowed)
        assert code == 3 and json.loads(err)["error"]["type"] == "auth"
        # Another credential that works must not hide that this one does not.
        for other in ({"ACME_KEY": "good"}, {"ACME_KEY_COMMAND": "echo good"}):
            assert cli(*LOGIN, piped="wrong", env=allowed | other)[0] == 3
            code, out, _ = cli(*LOGIN, piped="good", env=allowed | other)
            result = json.loads(out)
            assert code == 0 and result["verified"] is True
            assert f"commands use {next(iter(other))} instead of this login" in result["note"]
        for bad in ("to\u2014ken", "to\rken"):
            code, _, err = cli(*LOGIN, piped=bad, env=allowed)
            assert code == 3 and "not saved: the credential for key" in err
            code, _, err = cli("me", env=allowed | {"ACME_KEY": bad})
            assert code == 4 and "characters HTTP cannot carry" in err and "ken" not in err
        code, out, _ = cli(*LOGIN, "--dry-run", piped="good", env=allowed)
        assert code == 0 and "not checked: --dry-run" in json.loads(out)["check"]
        code, out, _ = cli(*LOGIN, piped="good", env=allowed)
        assert code == 0 and json.loads(out)["verified"] is True


def test_signing_in_while_the_server_is_down_is_saved(tmp_path: Path) -> None:
    cli = acme(token_api("http://127.0.0.1:1"), tmp_path)
    code, out, _ = cli(*LOGIN, piped="token", env={"ACME_ALLOW_PRIVATE": "1"})
    result = json.loads(out)
    assert code == 0 and result["verified"] is False and "note" not in result
    assert "not checked: HTTP request failed" in result["check"]


def test_signing_in_says_why_a_login_was_not_checked(
    url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allowed = {"ACME_ALLOW_PRIVATE": "1"}

    def check(cli: Cli, *argv: str, **env: str) -> str:
        code, out, _ = cli(*argv, piped="token", env=allowed | env)
        result = json.loads(out)
        assert code == 0 and result["verified"] is False
        return str(result["check"])

    cli = acme(token_api(url), tmp_path)
    memory = check(cli, *LOGIN, ACME_CREDENTIAL_STORE="memory")
    assert memory == "not checked: ACME_CREDENTIAL_STORE=memory keeps no login"
    # A command is not run: it could fail with a secret in its message, or ask a person.
    ran = "codapact.runtime.credentials._run"
    monkeypatch.setattr(ran, lambda _: pytest.fail("ran the command"))
    for command in ("print-token", 'unclosed "quote'):
        env = allowed | {"ACME_KEY_COMMAND": command}
        code, out, _ = cli(*LOGIN, piped="t", env=env)
        assert code == 0 and json.loads(out)["verified"] is True
    pair = {"ACME_KEY_USERNAME": "other", "ACME_KEY_PASSWORD": "pw"}
    login = ("auth", "login", "--username", "me", "--with-token")
    basic = acme(basic_api(url), tmp_path / "pair")
    for env, expected in ((pair, True), ({"ACME_KEY_PASSWORD": "pw"}, False)):
        code, out, _ = basic(*login, piped="pw", env=allowed | env)
        assert (
            code == 0 and ("ACME_KEY_USERNAME and" in json.loads(out).get("note", "")) == expected
        )
    cli.auth_config = {"key": {"fields": {"pin": {}}}}
    fields = ("auth", "login", "--field", "pin=1")
    assert "set ACME_AUTH_PLUGIN" in check(cli, *fields)
    plugin = {"ACME_AUTH_PLUGIN": "tests.unit.test_private_servers:pin_plugin"}
    assert "ACME_KEY_PIN in the environment" in check(cli, *fields, ACME_KEY_PIN="2", **plugin)
    code, out, _ = cli(*fields, env=allowed | plugin)
    assert code == 0 and json.loads(out)["verified"] is True
    plugin = {"ACME_AUTH_PLUGIN": "tests.unit.test_private_servers:other_plugin"}
    assert "does not sign in to key" in check(cli, *fields, **plugin)
    plugin = {"ACME_AUTH_PLUGIN": "tests.unit.test_private_servers:strict_plugin"}
    strict = acme(token_api(url), tmp_path / "strict")
    strict.auth_config = cli.auth_config
    code, _, err = strict(*fields, env=allowed | plugin)
    assert code == 3 and "that pin is wrong" in err
    cli.auth_config = {"key": {"browser": {"login_url": url, "cookies": ["sid"]}}}
    with monkeypatch.context() as patch:
        login = "codapact.runtime.cli_auth.AuthCommands.login"
        patch.setattr(login, lambda *_: {"scheme": "key"})
        code, out, _ = cli("auth", "login", env=allowed)
    assert code == 0 and "verified" not in json.loads(out)  # the sign-in page accepted it
    cli = acme(basic_api(url), tmp_path / "basic")
    asked = check(cli, "auth", "login", "--username", "me", "--no-save-secret")
    assert asked == "not checked: the password is asked when a command needs it"
    code, out, _ = cli(
        *("auth", "login", "--username", "me", "--no-save-secret"), answers="\n", env=allowed
    )
    assert code == 0 and "the password is asked" in json.loads(out)["check"]
    doctor = Doctor("acme", "1", "ACME", {}, lambda: cli.api, lambda: ({}, {}), lambda: ROW)
    assert doctor.check_login(cli.api, "key", "", "default", None).status == "skip"


def pin_plugin(context: AuthContext) -> dict[str, str]:
    """Send the declared field as the token."""
    return {"key": context.fields("key", required=False).get("pin", "")}


def other_plugin(_: AuthContext) -> dict[str, str]:
    """Serve another scheme only."""
    return {"other": "token"}


def strict_plugin(context: AuthContext) -> dict[str, str]:
    """Refuse the declared field once it is saved."""
    if context.fields("key", required=False):
        raise AuthError("that pin is wrong")
    return {}


def test_signing_in_with_oauth_uses_the_token_just_issued(tmp_path: Path) -> None:
    issued: list[str] = []

    def api_server(request: HttpRequest) -> HttpResponse:
        if request.url.endswith("/token"):
            issued.append(request.url)
            token = {"access_token": "issued", "token_type": "Bearer", "expires_in": 20}
            return json_response(200, token)
        return json_response(200, {"name": "me"})

    with serve(api_server) as url:
        cli = acme(me_api(url, url + "/token"), tmp_path)
        env = {"ACME_ALLOW_PRIVATE": "1"}
        env |= {"ACME_SSO_CLIENT_ID": "id", "ACME_SSO_CLIENT_SECRET": "s3cret"}
        login = ("auth", "login", "--flow", "client_credentials")
        result = json.loads(cli(*login, env=env)[1])
        assert result["verified"] is True and "note" not in result and len(issued) == 1
        result = json.loads(cli(*LOGIN, piped="token", env=env)[1])
        assert "commands use the configured OAuth client credentials" in result["note"]
        assert result["verified"] is True and len(issued) == 1


def test_signing_in_to_an_endpoint_with_a_query(url: str, tmp_path: Path) -> None:
    cli = acme(token_api(url + "/api?tenant=1"), tmp_path)
    code, out, _ = cli(*LOGIN, piped="token")
    assert code == 0 and f"trust allow-private {url}" in json.loads(out)["note"]


def test_a_login_check_never_repeats_what_a_graphql_server_says(tmp_path: Path) -> None:
    api = token_api(NAS)

    def call(*_: str) -> None:
        raise GraphQLResponseError("get_me", [{"message": "bad token s3cret"}], None)

    doctor = Doctor("acme", "1", "ACME", {}, lambda: api, lambda: ({}, {}), lambda: ROW, call=call)
    found = doctor.check_login(api, "key", "saved login", "default", None)
    assert (found.status, found.code) == ("fail", 1) and "s3cret" not in found.detail


def test_signing_in_over_plain_http_uses_the_flag(
    url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("no_proxy", "")
    monkeypatch.setenv("http_proxy", url)  # which resolves the name, so nobody knows its address
    cli = acme(token_api("http://api.example"), tmp_path)
    code, out, _ = cli(*LOGIN, "--allow-private", piped="token")
    result = json.loads(out)
    assert code == 0 and result["verified"] is True
    assert "later commands refuse this server: plaintext HTTP" in result["note"]


ROW = Check("config", "ok", "")


def basic_api(url: str) -> Api:
    """``GET /me`` with a username and password."""
    api = token_api(url)
    (scheme,) = api.auth_schemes
    return replace(api, auth_schemes=(replace(scheme, kind=AuthKind.BASIC),))


def test_signing_in_goes_by_what_later_commands_find(url: str, tmp_path: Path) -> None:
    for value, ruled_out in (("1", False), ("0", True)):
        cli = acme(token_api(url), tmp_path / value)
        env = {"ACME_ALLOW_PRIVATE": value}
        for answers, piped in ((None, "token"), ("\ntoken\n", "")):
            login = (*LOGIN, "--allow-private")
            code, out, _ = cli(*login, answers=answers, piped=piped, env=env)
            note = json.loads(out).get("note", "")
            assert code == 0 and ("ruled out by allow_private (env" in note) == ruled_out
            assert "trust allow-private" not in note and "Connect to" not in cli.prompts
        assert (cli("me", env=env)[0] == 4) == ruled_out and saved(cli) == set()


def test_signing_in_to_a_relative_server_still_works(tmp_path: Path) -> None:
    code, out, _ = acme(token_api("/api/v1"), tmp_path)(*LOGIN, piped="token")
    assert code == 0 and "note" not in json.loads(out)


@pytest.mark.parametrize("server", ["https://your-domain.example", "https://{site}.example"])
def test_signing_in_looks_up_no_placeholder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: str
) -> None:
    looked_up: list[str] = []

    def getaddrinfo(host: str, *_: object, **__: object) -> list[Any]:
        looked_up.append(host)
        return []

    monkeypatch.setattr("codapact.core.net.socket.getaddrinfo", getaddrinfo)
    assert acme(token_api(server), tmp_path)(*LOGIN, piped="token")[0] == 0
    assert looked_up == []


def test_signing_in_survives_an_unusable_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("https_proxy", "https://proxy.example:443")
    monkeypatch.setenv("no_proxy", "")
    code, out, _ = acme(token_api(NAS), tmp_path)(*LOGIN, piped="token")
    assert code == 0 and "note" not in json.loads(out)


def test_signing_in_covers_the_token_server(url: str, tmp_path: Path) -> None:
    secrets = {"ACME_SSO_CLIENT_ID": "id", "ACME_SSO_CLIENT_SECRET": "s3cret"}
    login = ("auth", "login", "--flow", "client_credentials", "--allow-private")
    with serve(answer) as other:
        cli = acme(me_api(url, other + "/token"), tmp_path / "two")
        note = json.loads(cli(*login, env=secrets)[1])["note"]
        for server in (url, other):
            assert note.count(f"trust allow-private {server}") == 1
        assert cli(*login, answers="\ny\ny\n", env=secrets)[0] == 0
        assert saved(cli) == {url, other} and cli("me", env=secrets)[0] == 0
    cli = acme(me_api(url, url + "/token"), tmp_path / "one")
    code, out, _ = cli(*login, answers="n\n", env=secrets)
    assert code == 0 and cli.prompts.count("Connect to this server?") == 1
    assert json.loads(out)["note"].count("trust allow-private") == 1


def test_signing_in_needs_no_lookup(tmp_path: Path, names: Resolver) -> None:
    names()  # offline
    code, out, _ = acme(token_api(NAS), tmp_path)(*LOGIN, piped="token")
    assert code == 0 and "note" not in json.loads(out)


def test_doctor_reports_a_private_server(cli: Cli, url: str) -> None:
    rows = {r["check"]: r for r in json.loads(cli("doctor")[1])}
    assert rows["base url"]["status"] == "fail"
    assert f"trust allow-private {url}" in rows["base url"]["fix"]
    cli("trust", "allow-private", url)
    rows = {r["check"]: r for r in json.loads(cli("doctor")[1])}
    assert (rows["base url"]["status"], rows["connectivity"]["status"]) == ("ok", "ok")


def test_doctor_offers_no_permission_a_public_address_cannot_get(cli: Cli) -> None:
    out = cli("doctor", "--offline", "--base-url", "http://1.1.1.1")[1]
    row = next(r for r in json.loads(out) if r["check"] == "base url")
    assert row["status"] == "fail" and "trust allow-private" not in json.dumps(row)


def test_doctor_knows_what_a_proxy_rules_out(cli: Cli, monkeypatch: pytest.MonkeyPatch) -> None:
    def row() -> dict[str, str]:
        out = cli("doctor", "--offline", "--base-url", "http://nas.lan")[1]
        return next(r for r in json.loads(out) if r["check"] == "base url")

    monkeypatch.setenv("no_proxy", "")
    monkeypatch.setenv("http_proxy", "https://unusable.example")
    assert "trust allow-private http://nas.lan:80" in row()["fix"]
    cli("trust", "allow-private", "http://nas.lan")
    assert row()["status"] == "ok"
    monkeypatch.setenv("http_proxy", "http://proxy.example:3128")
    assert row()["status"] == "fail" and "trust allow-private" not in json.dumps(row())


def test_a_damaged_list_keeps_the_certificate(cli: Cli) -> None:
    assert cli("trust", "add", "nas.lan", "a" * 64)[0] == 0
    cli.known.with_name("private_servers.json").write_text("{")
    code, _, err = cli("trust", "remove", "nas.lan")
    assert code == 2 and "is damaged" in err and "nas.lan:443" in cli.known.read_text()


def test_a_sign_in_server_is_allowed_separately(url: str, tmp_path: Path) -> None:
    with serve(answer) as other:
        cli = acme(me_api(url, other + "/token"), tmp_path)
        secrets = {"ACME_SSO_CLIENT_ID": "id", "ACME_SSO_CLIENT_SECRET": "s3cret"}
        login = ("auth", "login", "--flow", "client_credentials")
        code, _, err = cli(*login, env=secrets)
        assert code == 4 and f"acme trust allow-private {other}" in err
        assert cli(*login, answers="y\ny\n", env=secrets)[0] == 0
        assert saved(cli) == {url, other}


def test_a_refused_address_is_not_retried(url: str) -> None:
    waits: list[float] = []
    api = me_api(url.replace("http:", "https:"))
    client = RuntimeClient(api, middleware=(Retry(sleep=waits.append),))
    with pytest.raises(PrivateAddressError):
        client.call("get_me", {})
    assert waits == []
