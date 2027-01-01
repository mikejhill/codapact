"""Certificates trusted by fingerprint, and skipped validation, against real TLS servers."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import socket
import ssl
import sys
import threading
from collections.abc import Generator
from pathlib import Path
from typing import Any, override

import pytest
import trustme

from codapact.core.certificates import (
    UntrustedCertificateError,
    fingerprint,
    origin,
    parse_fingerprint,
    show_fingerprint,
)
from codapact.core.errors import ConfigError, TransportError
from codapact.core.net import HttpRequest, HttpResponse, SafeHttpClient
from codapact.model.api import Api
from codapact.runtime import Retry, RuntimeClient
from codapact.runtime.cli import CliRuntime
from codapact.runtime.errors import AuthError
from codapact.runtime.trust import KnownServers, PinnedServers, parse_origin
from tests.support import json_response, openapi, serve

CA = trustme.CA()


class Site:
    """A TLS server with its own certificate that records every request it receives."""

    def __init__(self) -> None:
        self.requests: list[HttpRequest] = []
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        self.context = context
        self.renew()
        self.url = ""

    def renew(self) -> None:
        """Present a new certificate from now on."""
        issued = CA.issue_cert("127.0.0.1")
        issued.configure_cert(self.context)
        pem = issued.cert_chain_pems[0].bytes().decode()
        self.sha256 = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()

    @property
    def shown(self) -> str:
        return show_fingerprint(self.sha256)

    @property
    def origin(self) -> str:
        return self.url.removeprefix("https://")

    def answer(self, request: HttpRequest) -> HttpResponse:
        self.requests.append(request)
        if request.url.endswith("/token"):
            return json_response(200, {"access_token": "issued", "token_type": "Bearer"})
        return json_response(200, {"name": "me"})


def _site() -> Generator[Site]:
    site = Site()
    with serve(site.answer, site.context) as url:
        site.url = url
        yield site


site = pytest.fixture(_site, name="site")
other = pytest.fixture(_site, name="other")


@pytest.fixture(autouse=True)
def _own_trust_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)


def get(url: str) -> HttpRequest:
    return HttpRequest("GET", url + "/me", {"Authorization": "Bearer secret"})


def client(**options: Any) -> SafeHttpClient:
    return SafeHttpClient(allow_private=True, trust_env=False, timeout=5, **options)


# ------------------------------------------------------------ names


def test_fingerprints_are_read_as_people_copy_them() -> None:
    digest = fingerprint(b"certificate")
    shown = show_fingerprint(digest)
    assert len(shown) == 95 and shown == shown.upper()
    for text in (digest, shown, f" {shown.lower()}\n", f"sha256 Fingerprint={shown}"):
        assert parse_fingerprint(text) == digest
    for bad in ("", "AA:BB", digest + "0", "g" * 64):
        with pytest.raises(ConfigError, match="not a SHA-256 certificate fingerprint"):
            parse_fingerprint(bad)


def test_origins_name_host_and_port() -> None:
    assert origin("NAS.lan", 8443) == "nas.lan:8443"
    for text, name in {
        "NAS.lan": "nas.lan:443",
        "nas.lan:8443": "nas.lan:8443",
        "https://nas.lan:8443/": "nas.lan:8443",
        "[::1]:8443": "[::1]:8443",
    }.items():
        assert parse_origin(text) == name
    for bad in ("", "http://nas.lan", "nas.lan/v1", "nas.lan?x=1", "nas.lan:port", "a b"):
        with pytest.raises(ConfigError, match="is not a server"):
            parse_origin(bad)


# ------------------------------------------------------------ transport


def test_an_untrusted_server_receives_nothing(site: Site) -> None:
    with pytest.raises(UntrustedCertificateError) as caught:
        client().send(get(site.url))
    error = caught.value
    assert isinstance(error, TransportError)
    assert (error.origin, error.fingerprint) == (site.origin, site.sha256)
    assert error.accepted is None and not error.public
    assert error.reason and error.reason in str(error) and site.shown in str(error)
    assert site.requests == []


def test_the_named_fingerprint_is_trusted_for_that_server_only(site: Site, other: Site) -> None:
    trust = PinnedServers({site.origin: site.shown})
    assert client(trust=trust).send(get(site.url)).status == 200
    with pytest.raises(UntrustedCertificateError) as caught:
        client(trust=trust).send(get(other.url))
    assert caught.value.origin == other.origin
    assert len(site.requests) == 1 and other.requests == []


def test_a_changed_certificate_is_refused_unless_a_person_accepts_it(site: Site) -> None:
    before = site.sha256
    known = KnownServers(None)
    known.add(site.origin, before)
    assert client(trust=known).send(get(site.url)).status == 200
    site.renew()
    with pytest.raises(UntrustedCertificateError, match="has changed") as caught:
        client(trust=known).send(get(site.url))
    assert (caught.value.accepted, caught.value.fingerprint) == (before, site.sha256)
    assert site.shown in str(caught.value) and show_fingerprint(before) in str(caught.value)
    asked: list[str | None] = []
    known.ask = lambda problem: bool(asked.append(problem.accepted))
    for _ in range(2):  # declined once, it is not asked again in this run
        with pytest.raises(UntrustedCertificateError, match="has changed"):
            client(trust=known).send(get(site.url))
    assert asked == [before] and known.accepted(site.origin) == before
    assert len(site.requests) == 1
    accepting = KnownServers(None, ask=lambda _: True)
    accepting.add(site.origin, before)
    assert client(trust=accepting).send(get(site.url)).status == 200
    assert accepting.accepted(site.origin) == site.sha256


def test_a_trust_that_records_every_offer_never_replaces_a_certificate(site: Site) -> None:
    class Recording:
        def accepted(self, origin: str) -> str | None:
            return "3" * 64

        def offer(self, problem: UntrustedCertificateError) -> bool:
            raise AssertionError("offered a changed certificate")

    with pytest.raises(UntrustedCertificateError, match="has changed"):
        client(trust=Recording()).send(get(site.url))


@pytest.mark.parametrize("meanwhile", ["1" * 64, None])
def test_a_yes_replaces_only_the_certificate_it_was_asked_about(
    site: Site, meanwhile: str | None
) -> None:
    def ask(_: UntrustedCertificateError) -> bool:
        if meanwhile:
            known.add(site.origin, meanwhile)
        else:
            known.remove(site.origin)
        return True

    known = KnownServers(None, ask=ask)
    known.add(site.origin, "2" * 64)
    with pytest.raises(UntrustedCertificateError):
        client(trust=known).send(get(site.url))
    assert known.accepted(site.origin) == meanwhile and site.requests == []


def test_a_certificate_swapped_during_the_question_is_refused(site: Site) -> None:
    def ask(problem: UntrustedCertificateError) -> bool:
        site.renew()
        return True

    with pytest.raises(UntrustedCertificateError, match="has changed"):
        client(trust=KnownServers(None, ask=ask)).send(get(site.url))
    assert site.requests == []


def test_a_certificate_accepted_elsewhere_during_the_question_stays(
    site: Site, tmp_path: Path
) -> None:
    path = tmp_path / "known_servers.json"

    def ask(problem: UntrustedCertificateError) -> bool:
        KnownServers(path).add(problem.origin, "a" * 64)
        return True

    known = KnownServers(path, ask=ask)
    with pytest.raises(UntrustedCertificateError, match="has changed"):
        client(trust=known).send(get(site.url))
    assert known.accepted(site.origin) == "a" * 64 and site.requests == []


def test_an_offer_that_records_nothing_is_asked_once(site: Site) -> None:
    asked: list[str] = []

    class Forgetful:
        def accepted(self, origin: str) -> str | None:
            return None

        def offer(self, problem: UntrustedCertificateError) -> bool:
            asked.append(problem.origin)
            return True

    with pytest.raises(UntrustedCertificateError):
        client(trust=Forgetful()).send(get(site.url))
    assert asked == [site.origin] and site.requests == []


def test_a_server_that_becomes_trusted_needs_no_fingerprint(
    site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = tmp_path / "ca.pem"
    CA.cert_pem.write_to_path(str(bundle))
    known = KnownServers(None, ask=lambda _: pytest.fail("offered a valid certificate"))
    known.add(site.origin, "0" * 64)  # what it presented before
    monkeypatch.setenv("SSL_CERT_FILE", str(bundle))
    assert client(trust=known).send(get(site.url)).status == 200


def test_insecure_checks_and_stores_nothing(site: Site) -> None:
    known = KnownServers(None, ask=lambda _: pytest.fail("asked although insecure"))
    known.add(site.origin, "0" * 64)
    before = known.all()
    assert client(insecure=True, trust=known).send(get(site.url)).status == 200
    assert known.all() == before


@pytest.mark.parametrize("value", ["false", "0", "", None])
def test_insecure_takes_only_a_boolean(value: Any) -> None:
    with pytest.raises(ConfigError, match="insecure must be True or False"):
        SafeHttpClient(insecure=value)


def test_a_damaged_list_stops_the_request(site: Site, tmp_path: Path) -> None:
    path = tmp_path / "known_servers.json"
    path.write_text("[]")
    with pytest.raises(ConfigError, match="is damaged"):
        client(trust=KnownServers(path, ask=lambda _: True)).send(get(site.url))
    assert site.requests == []


def test_a_server_that_hangs_up_is_an_ordinary_failure() -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:

        def hang_up() -> None:
            server.accept()[0].close()

        threading.Thread(target=hang_up, daemon=True).start()
        with pytest.raises(TransportError, match="HTTP request failed"):
            client().send(get(f"http://127.0.0.1:{server.getsockname()[1]}"))


def test_a_server_that_speaks_no_tls_is_an_ordinary_failure() -> None:
    with (
        serve(lambda _: HttpResponse(200, {}, b"")) as url,
        pytest.raises(TransportError, match="HTTP request failed") as caught,
    ):
        client(insecure=True).send(get(url.replace("http:", "https:")))
    assert not isinstance(caught.value, UntrustedCertificateError)


class Tunnel:
    """A ``CONNECT`` proxy that forwards every tunnel to one server."""

    def __init__(self, target: str) -> None:
        host, _, port = target.partition(":")
        self.target = (host, int(port))
        self.opened: list[bytes] = []
        self.server = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.server.getsockname()[1]}"
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            head = b""
            while b"\r\n\r\n" not in head:
                head += conn.recv(4096)
            self.opened.append(head.split(b"\r\n", 1)[0])
            upstream = socket.create_connection(self.target)
            conn.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
            for a, b in ((conn, upstream), (upstream, conn)):
                threading.Thread(target=self._copy, args=(a, b), daemon=True).start()

    @staticmethod
    def _copy(source: socket.socket, sink: socket.socket) -> None:
        try:
            while data := source.recv(65536):
                sink.sendall(data)
            sink.shutdown(socket.SHUT_WR)
        except OSError:
            return


def test_a_proxied_server_is_checked_through_the_tunnel(site: Site) -> None:
    tunnel = Tunnel(site.origin)
    asked: list[UntrustedCertificateError] = []

    def ask(problem: UntrustedCertificateError) -> bool:
        asked.append(problem)
        return True

    try:
        trust = KnownServers(None, ask=ask)
        response = SafeHttpClient(proxy=tunnel.url, timeout=5, trust=trust).send(
            get("https://nas.example")
        )
    finally:
        tunnel.server.close()
    assert response.status == 200 and len(site.requests) == 1
    assert [(p.origin, p.fingerprint, p.public) for p in asked] == [
        ("nas.example:443", site.sha256, False)
    ]
    # Validation, reading the certificate, and the request after the answer.
    assert tunnel.opened == [b"CONNECT nas.example:443 HTTP/1.1"] * 3


def test_a_public_address_is_reported(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    host, _, port = site.origin.partition(":")
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda *_, **__: [(0, 0, 0, "", ("93.184.216.34", 443))]
    )
    monkeypatch.setattr(
        socket, "create_connection", lambda *_, **options: _direct(host, int(port), options)
    )
    with pytest.raises(UntrustedCertificateError) as caught:
        SafeHttpClient(trust_env=False).send(get("https://api.example.com"))
    assert caught.value.public


def _direct(host: str, port: int, options: dict[str, Any]) -> socket.socket:
    sock = socket.socket()
    sock.settimeout(options.get("timeout"))
    sock.connect((host, port))
    return sock


# ------------------------------------------------------------ library


def me_api(url: str, token_url: str = "") -> Api:
    """``GET /me``, with OAuth client credentials when ``token_url`` is given."""
    doc: dict[str, Any] = {
        "openapi": "3.0.3",
        "info": {"title": "Acme", "version": "1"},
        "servers": [{"url": url}],
        "paths": {
            "/me": {
                "get": {
                    "operationId": "get_me",
                    "responses": {
                        "200": {
                            "description": "ok",
                            "content": {"application/json": {"schema": {"type": "object"}}},
                        }
                    },
                }
            }
        },
    }
    if token_url:
        flow = {"clientCredentials": {"tokenUrl": token_url, "scopes": {}}}
        doc["components"] = {"securitySchemes": {"sso": {"type": "oauth2", "flows": flow}}}
        doc["security"] = [{"sso": []}]
    api = openapi(doc).api
    assert api is not None
    return api


def test_library_trusts_a_named_fingerprint_or_skips_validation(site: Site) -> None:
    api = me_api(site.url)
    options: list[dict[str, Any]] = [
        {"server_fingerprints": {site.origin: site.shown}},
        {"insecure": True},
    ]
    for extra in options:
        assert RuntimeClient(api, allow_private=True, **extra).call("get_me", {}) == {"name": "me"}
    with pytest.raises(ConfigError, match="not a SHA-256"):
        RuntimeClient(api, server_fingerprints={site.origin: "AA"})


def test_an_untrusted_certificate_is_not_retried(site: Site) -> None:
    middleware = (Retry(sleep=lambda _: pytest.fail("retried")),)
    with pytest.raises(UntrustedCertificateError):
        RuntimeClient(me_api(site.url), allow_private=True, middleware=middleware).call(
            "get_me", {}
        )


# ------------------------------------------------------------ the saved list


def test_accepted_servers_survive_and_can_be_replaced(tmp_path: Path) -> None:
    path = tmp_path / "acme" / "known_servers.json"
    known = KnownServers(path)
    assert known.all() == {} and known.accepted("a:443") is None
    known.add("a:443", "1" * 64)
    known.add("b:443", "2" * 64)
    known.add("a:443", "3" * 64)
    again = KnownServers(path)
    assert again.accepted("a:443") == "3" * 64 and list(again.all()) == ["a:443", "b:443"]
    removed = [again.remove("a:443"), again.remove("a:443")]
    assert removed == ["3" * 64, None]
    assert list(known.all()) == ["b:443"]
    assert [p.name for p in path.parent.iterdir() if p.suffix != ".lock"] == [path.name]


@pytest.mark.parametrize(
    "text",
    ["{", "[]", "{}", '{"servers": []}', '{"servers": {"a:443": {}}}']
    + [
        '{"servers": {"a:443": {"sha256": "aa", "accepted": "2026-01-01"}}}',
        '{"servers": {"a": 1}}',
    ],
)
def test_a_damaged_list_is_an_error_and_stays_as_it_is(tmp_path: Path, text: str) -> None:
    path = tmp_path / "known_servers.json"
    path.write_text(text)
    with pytest.raises(ConfigError, match="is damaged"):
        KnownServers(path).accepted("a:443")
    with pytest.raises(ConfigError, match="is damaged"):
        KnownServers(path).add("a:443", "1" * 64)
    assert path.read_text() == text


def test_a_hand_written_list_is_read_unless_it_contradicts_itself(tmp_path: Path) -> None:
    path = tmp_path / "known_servers.json"
    one, two = '{"sha256": "' + "1" * 64 + '"}', '{"sha256": "' + "2" * 64 + '"}'
    path.write_text(f'{{"servers": {{"NAS.lan": {one}}}}}')
    assert KnownServers(path).accepted("nas.lan:443") == "1" * 64
    for text in (
        f'{{"servers": {{"a:443": {one}}}, "servers": {{}}}}',
        f'{{"servers": {{"a:443": {one}, "a:443": {two}}}}}',
        f'{{"servers": {{"a:443": {one}, "A": {two}}}}}',
    ):
        path.write_text(text)
        with pytest.raises(ConfigError, match="is damaged"):
            KnownServers(path).accepted("a:443")


def test_the_list_changes_only_under_its_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "known_servers.json"
    lock = tmp_path / "known_servers.json.lock"
    lock.mkdir()  # cannot be opened
    with pytest.raises(ConfigError, match="cannot write"):
        KnownServers(path).add("a:443", "1" * 64)
    lock.rmdir()

    def busy(*_: object, **__: object) -> None:
        raise AuthError("locked by another command")

    monkeypatch.setattr("codapact.runtime.trust.locked", busy)
    with pytest.raises(ConfigError, match="locked by another command"):
        KnownServers(path).add("a:443", "1" * 64)
    assert not path.exists()


def test_unreadable_and_unwritable_lists_are_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ConfigError, match="cannot read"):
        KnownServers(tmp_path).all()  # a directory
    path = tmp_path / "known_servers.json"

    def refuse(*_: object) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr("os.replace", refuse)
    with pytest.raises(ConfigError, match="cannot write .*Permission denied"):
        KnownServers(path).add("a:443", "1" * 64)
    assert not path.exists() and not list(tmp_path.glob(".known-servers-*"))


# ------------------------------------------------------------ command line


class Terminal(io.StringIO):
    @override
    def isatty(self) -> bool:
        return True


class Cli:
    """A CLI for ``GET /me`` with its own settings directory."""

    def __init__(self, api: Api, config: Path, program: str = "acme") -> None:
        self.api = api
        self.program = program
        self.known = config / program / "known_servers.json"
        self.env = {
            "XDG_CONFIG_HOME": str(config),
            "ACME_ALLOW_PRIVATE": "1",
            "ACME_CREDENTIAL_STORE": "file",
        }
        self.auth_config: dict[str, Any] | None = None
        self.prompts = ""
        self.console = True

    def __call__(
        self,
        *argv: str,
        answers: str | None = None,
        taken: bool = False,
        env: dict[str, str] | None = None,
        piped: str = "",
    ) -> tuple[int, str, str]:
        """Run ``argv``; ``answers`` is what a person types, ``None`` means no terminal."""
        runtime = CliRuntime(
            self.program,
            "ACME",
            {**self.env, **(env or {})},
            model=lambda: self.api,
            auth_config=self.auth_config,
        )

        def parser() -> argparse.ArgumentParser:
            root = runtime.parser()
            commands = root.add_subparsers(dest="command", metavar="COMMAND", required=True)
            me = commands.add_parser("trust" if taken else "me")
            runtime.add_global_options(me, hidden=True)
            me.add_argument("--color", nargs="?")
            me.set_defaults(
                handler=lambda client, _: client.call("get_me", {}), meta={"read_only": True}
            )
            runtime.add_builtins(commands)
            return root

        def make(options: dict[str, Any]) -> RuntimeClient:
            # Clients generated by earlier versions take none of these.
            assert not {"insecure", "trust", "private_access"} & set(options)
            return RuntimeClient(self.api, **options)

        out, err = io.StringIO(), io.StringIO()
        with pytest.MonkeyPatch.context() as patch:
            terminal = Terminal()
            typed = io.StringIO(piped) if answers is None else Terminal(answers)
            patch.setattr(sys, "stdin", typed)
            patch.setattr(sys, "stderr", terminal)
            patch.setattr("codapact.runtime.cli._windows_console", lambda _: self.console)
            code = runtime.main(parser, make, lambda: self.api, argv, stdout=out, stderr=err)
            self.prompts = terminal.getvalue()
        return code, out.getvalue(), err.getvalue()


@pytest.fixture
def cli(site: Site, tmp_path: Path) -> Cli:
    return Cli(me_api(site.url), tmp_path)


def test_first_use_is_accepted_once(cli: Cli, site: Site) -> None:
    code, out, err = cli("me", answers="y\n")
    assert (code, json.loads(out), err) == (0, {"name": "me"}, "")
    assert f"The certificate of {site.origin} is not trusted" in cli.prompts
    assert f"  SHA-256: {site.shown}\n" in cli.prompts
    assert "ask again only if it changes" in " ".join(cli.prompts.split())
    assert "public address" not in cli.prompts
    assert json.loads(cli.known.read_text())["servers"][site.origin]["sha256"] == site.sha256
    assert cli("me", answers="")[0] == 0 and cli.prompts == ""
    assert cli("me")[0] == 0


def test_each_program_accepts_a_server_itself(cli: Cli, tmp_path: Path) -> None:
    assert cli("me", answers="yes\n")[0] == 0
    second = Cli(cli.api, tmp_path, "bcme")
    assert second("me")[0] == 4 and not second.known.exists()


@pytest.mark.parametrize("answers", ["", "\n", "n\n", "yep\n"])  # "": the null device on Windows
def test_anything_but_yes_declines(cli: Cli, site: Site, answers: str) -> None:
    code, out, err = cli("me", answers=answers)
    assert (code, out) == (4, "") and "is not trusted" in err
    assert not cli.known.exists() and site.requests == []


def test_without_a_terminal_the_error_names_the_command(cli: Cli, site: Site) -> None:
    code, _, err = cli("me")
    assert code == 4 and cli.prompts == ""
    command = f"acme trust add {site.origin}"
    assert f"a person can accept it on a terminal: run {command}," in err
    assert site.shown in err and site.shown not in err[err.index(command) :]
    assert cli(*command.split()[1:], answers="y\n")[0] == 0
    assert cli("me")[0] == 0


def test_json_errors_and_read_only_mode_do_not_ask(cli: Cli, site: Site) -> None:
    code, _, err = cli("me", "--error-format", "json", answers="y\n")
    error = json.loads(err)["error"]
    assert (code, error["type"], error["exit_code"]) == (4, "certificate", 4)
    details = {"server": site.origin, "fingerprint": site.shown, "accepted": None}
    assert error["details"] == details
    assert cli("me", "--read-only", answers="y\n")[0] == 4
    assert cli.prompts == "" and not cli.known.exists()
    for change in (("add", site.origin, site.shown), ("remove", site.origin)):
        code, _, err = cli("--read-only", "trust", *change)
        assert code == 2 and "read-only mode is on" in err
    assert cli("--read-only", "trust", "list")[0] == 0


def test_a_changed_certificate_takes_more_than_a_yes(cli: Cli, site: Site) -> None:
    assert cli("me", answers="y\n")[0] == 0
    before = site.shown
    site.renew()
    code, _, err = cli("me", "--error-format", "json", answers="y\n")
    error = json.loads(err)["error"]
    assert code == 4 and error["details"]["accepted"] == before
    assert cli.prompts == ""
    code, _, err = cli("me")  # as an agent runs it
    assert code == 4 and f"acme trust add {site.origin}, which" in err
    for typed in ("y\n", "yes\n", "\n", ""):
        code, _, err = cli("me", answers=typed)
        assert code == 4 and "has changed" in err
    assert "WARNING: the certificate" in cli.prompts and "intercepting" in cli.prompts
    assert before in cli.prompts and site.shown in cli.prompts
    assert cli("me", answers="Replace\n")[0] == 0
    assert "in place of the old one" in " ".join(cli.prompts.split())
    assert cli("me")[0] == 0
    before = site.shown
    site.renew()
    code, out, _ = cli("trust", "add", site.origin, site.shown)
    assert code == 0 and json.loads(out)["replaced"] == before
    assert cli("me")[0] == 0


def test_trust_add_shows_the_certificate_and_asks(cli: Cli, site: Site) -> None:
    add = ("trust", "add", site.origin)
    assert cli(*add)[0] == 4
    assert cli(*add, "--dry-run", answers="y\n")[0] == 4 and cli.prompts == ""
    assert cli(*add, answers="n\n")[0] == 4 and not cli.known.exists()
    code, out, _ = cli(*add, "--insecure", "--timeout", "5", answers="y\n")
    assert code == 0
    assert json.loads(out) == {"server": site.origin, "fingerprint": site.shown}
    code, out, _ = cli(*add)
    assert code == 0 and "already trusted" in json.loads(out)["unchanged"]
    before = site.shown
    site.renew()
    code, out, _ = cli(*add, answers="replace\n")
    expected = {"server": site.origin, "fingerprint": site.shown, "replaced": before}
    assert (code, json.loads(out)) == (0, expected)
    assert site.requests == []  # it only connects


def test_trust_add_asks_about_a_private_address_too(cli: Cli, site: Site) -> None:
    del cli.env["ACME_ALLOW_PRIVATE"]
    code, _, err = cli("trust", "add", site.origin)
    assert code == 4 and f"trust allow-private https://{site.origin}" in err
    assert cli("trust", "add", site.origin, answers="y\ny\n")[0] == 0
    assert cli("me")[0] == 0


def test_trust_add_reports_an_unreachable_server(cli: Cli) -> None:
    code, _, err = cli("trust", "add", "127.0.0.1:1")
    assert code == 4 and "HTTP request failed" in err


def test_memory_store_keeps_nothing(cli: Cli, site: Site) -> None:
    memory = {"ACME_CREDENTIAL_STORE": "memory"}
    assert cli("me", answers="y\n", env=memory)[0] == 0
    assert not cli.known.exists()
    code, _, err = cli("me", env=memory)
    assert code == 4 and "run the command on a terminal" in err
    for extra in ([], ["--dry-run"]):
        code, out, err = cli("trust", "add", site.origin, site.shown, *extra, env=memory)
        assert code == 2 and out == ""
        assert "not saved with ACME_CREDENTIAL_STORE=memory" in err
    assert not cli.known.exists()


def test_the_public_address_warning() -> None:
    problem = UntrustedCertificateError("api.example.com:443", "a" * 64, public=True)
    with pytest.MonkeyPatch.context() as patch:
        shown = Terminal()
        patch.setattr(sys, "stdin", Terminal("n\n"))
        patch.setattr(sys, "stderr", shown)
        assert not CliRuntime("acme", "ACME", {})._ask_certificate(problem)
    assert "This is a public address" in shown.getvalue()


def test_sign_in_and_api_servers_are_accepted_separately(
    site: Site, other: Site, tmp_path: Path
) -> None:
    cli = Cli(me_api(site.url, other.url + "/token"), tmp_path)
    secrets = {"ACME_SSO_CLIENT_ID": "id", "ACME_SSO_CLIENT_SECRET": "s3cret"}
    code, _, err = cli("me", answers="y\nn\n", env=secrets)
    assert code == 4 and f"{site.origin} is not trusted" in err
    assert len(other.requests) == 1 and site.requests == []
    assert cli("me", answers="y\n", env=secrets)[0] == 0
    assert site.requests[-1].headers["Authorization"] == "Bearer issued"
    assert set(json.loads(cli.known.read_text())["servers"]) == {site.origin, other.origin}


def test_signing_in_reports_an_untrusted_token_server(
    site: Site, other: Site, tmp_path: Path
) -> None:
    cli = Cli(me_api(site.url, other.url + "/token"), tmp_path)
    secrets = {"ACME_SSO_CLIENT_ID": "id", "ACME_SSO_CLIENT_SECRET": "s3cret"}
    login = ("auth", "login", "--flow", "client_credentials")
    code, _, err = cli(*login, env=secrets)
    assert code == 4 and f"acme trust add {other.origin}" in err
    assert cli(*login, answers="y\ny\n", env=secrets)[0] == 0


def test_a_refresh_reports_the_certificate_not_the_login(
    site: Site, other: Site, tmp_path: Path
) -> None:
    from codapact.runtime.oauth import ClientCredentials, MemoryTokenStore, OAuth2

    store = MemoryTokenStore()
    store.save("sso", {"access_token": "old", "refresh_token": "r", "expires_at": 1})
    grant = ClientCredentials(other.url + "/token", "id", "s3cret")
    auth = OAuth2(grant, store=store, http=client(), key="sso")
    scheme = me_api(site.url, other.url + "/token").auth_schemes[0]
    with pytest.raises(UntrustedCertificateError):
        auth.authenticate(get(site.url), scheme)
    (tmp_path / "known_servers.json").write_text("{")
    damaged = client(trust=KnownServers(tmp_path / "known_servers.json"))
    auth = OAuth2(grant, store=store, http=damaged, key="sso")
    with pytest.raises(ConfigError, match="is damaged"):
        auth.authenticate(get(site.url), scheme)


@pytest.mark.parametrize("how", ["flag", "environment", "file"])
def test_insecure_warns_on_every_run_and_stores_nothing(
    cli: Cli, site: Site, tmp_path: Path, how: str
) -> None:
    argv, env = ["me"], {}
    if how == "flag":
        argv.append("--insecure")
    elif how == "environment":
        env["ACME_INSECURE"] = "1"
    else:
        settings = tmp_path / "acme" / "config.json"
        settings.parent.mkdir()
        settings.write_text('{"insecure": true}')
    for _ in range(2):
        code, _, err = cli(*argv, answers="", env=env)
        assert code == 0 and err.count("warning: certificate validation is off") == 1
    assert cli.prompts == "" and not cli.known.exists()
    code, _, err = cli(*argv, "--error-format", "json", env=env)
    assert code == 0 and json.loads(err)["warning"]["type"] == "certificate"
    assert cli(*argv, "--dry-run", env=env)[2].count("validation is off") == 1


def test_insecure_is_never_on_by_accident(cli: Cli) -> None:
    code, _, err = cli("me", env={"ACME_INSECURE": "maybe"})
    assert code == 2 and "insecure (env ACME_INSECURE) must be true or false" in err
    for off in ("0", "false", ""):
        assert cli("me", env={"ACME_INSECURE": off})[0] == 4
    for argv in (["me", "--insec"], ["--insec", "me"], ["me", "--color", "--insec"]):
        with pytest.raises(SystemExit):
            cli(*argv)


def test_an_unseen_question_is_not_asked(cli: Cli, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("codapact.runtime.cli.sys.platform", "win32")
    cli.console = False  # the null device on Windows, which claims to be a terminal
    assert cli("me", answers="y\n")[0] == 4
    assert cli.prompts == "" and not cli.known.exists()


def test_the_insecure_warning_precedes_an_auth_plugin(
    cli: Cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = io.StringIO()

    def fail(*_: object, **__: object) -> None:
        assert "validation is off" in seen.getvalue()
        raise ConfigError("the plugin failed")

    monkeypatch.setattr("codapact.runtime.cli.build_cli_auth", fail)
    monkeypatch.setattr(sys, "stderr", seen)
    runtime = CliRuntime("acme", "ACME", {**cli.env, "ACME_INSECURE": "1"}, model=lambda: cli.api)
    with pytest.raises(ConfigError, match="the plugin failed"):
        runtime.settings(argparse.Namespace())


def test_doctor_reports_a_certificate_an_auth_plugin_met(
    cli: Cli, site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    def factory(*_: object, http: SafeHttpClient, **__: object) -> None:
        http.send(get(site.url))

    monkeypatch.setattr("codapact.runtime.cli.build_cli_auth", factory)
    code, out, _ = cli("doctor")
    row = json.loads(out)[-1]
    assert (code, row["check"]) == (4, "settings") and "acme trust add" in row["fix"]


def test_an_abbreviation_never_picks_the_neighbour_of_a_guarded_switch() -> None:
    parser = CliRuntime("acme", "ACME", {}).parser()
    parser.add_argument("--allow-overwrite", action="store_true")
    with pytest.raises(SystemExit):
        parser.parse_args(["--all"])
    assert parser.parse_args(["--allow-o"]).allow_overwrite


def test_doctor_reports_certificates(cli: Cli, site: Site) -> None:
    code, out, _ = cli("doctor")
    rows = {row["check"]: row for row in json.loads(out)}
    assert code == 4 and "is not trusted" in rows["connectivity"]["detail"]
    assert f"acme trust add {site.origin}, which" in rows["connectivity"]["fix"]
    code, out, err = cli("doctor", "--insecure")
    rows = {row["check"]: row for row in json.loads(out)}
    assert code == 0 and rows["certificates"]["status"] == "warn"
    assert rows["certificates"]["detail"] == "not validated (from flag --insecure)"
    assert err.count("validation is off") == 1
    code, out, _ = cli("doctor", answers="y\n")
    assert code == 0 and "certificates" not in out


def test_trust_commands(cli: Cli, site: Site) -> None:
    assert json.loads(cli("trust", "list")[1]) == []
    code, out, _ = cli("trust", "add", "NAS.lan", "a" * 64, "--dry-run")
    assert code == 0 and json.loads(out)["dry_run"] is True and not cli.known.exists()
    assert cli("trust", "add", "NAS.lan", "a" * 64)[0] == 0
    (row,) = json.loads(cli("trust", "list")[1])
    assert (row["server"], row["fingerprint"]) == ("nas.lan:443", show_fingerprint("a" * 64))
    table = cli("trust", "list", "-o", "table")[1]
    assert (
        table == f"nas.lan:443  (certificate accepted {row['accepted']})\n  {row['fingerprint']}\n"
    )
    code, out, _ = cli("trust", "remove", "nas.lan:443", "--dry-run")
    assert code == 0 and len(json.loads(cli("trust", "list")[1])) == 1
    assert cli("trust", "remove", "nas.lan")[0] == 0
    code, _, err = cli("trust", "remove", "nas.lan")
    assert code == 2 and "no certificate is accepted for nas.lan:443" in err
    assert cli("trust", "add", "nas.lan", "AA")[0] == 2


def test_an_api_with_its_own_trust_command_names_the_file(cli: Cli, site: Site) -> None:
    code, _, err = cli("trust", taken=True)
    assert code == 4 and str(cli.known) in err and "trust add" not in err
    entry = err[err.index("put {") + 4 : err.index(" in " + str(cli.known))]
    cli.known.parent.mkdir()
    cli.known.write_text(entry)  # following the hint works
    assert cli("trust", taken=True)[0] == 0


def test_resolved_settings_still_configure_a_client(cli: Cli) -> None:
    runtime = CliRuntime("acme", "ACME", {**cli.env, "ACME_INSECURE": "1"}, model=lambda: cli.api)
    options = runtime.settings(argparse.Namespace())
    options["max_response_bytes"] = 1000
    assert RuntimeClient(cli.api, **options).call("get_me", {}) == {"name": "me"}


def test_a_dry_run_without_credentials_warns_once(tmp_path: Path) -> None:
    cli = Cli(me_api("https://api.example", "https://sso.example/token"), tmp_path)
    code, _, err = cli("me", "--dry-run", "--insecure")
    assert code == 0 and err.count("validation is off") == 1
