"""Declared sign-in steps wired into the browser sign-in: settings, capture, renewal, login."""

from __future__ import annotations

import argparse
import io
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from codapact.core.errors import ConfigError, PluginError
from codapact.runtime.browser import (
    ASKED_AGAIN,
    OUTCOMES,
    BrowserAuth,
    BrowserLogin,
    guard_password,
    playwright_capture,
)
from codapact.runtime.signin_flow import FLOW_TYPED_NOTE, FlowRun
from codapact.targets.python.cli import _browser_settings
from tests.unit.test_browser_capture import LOGIN, FakeContext, FakeRoute, fake_playwright
from tests.unit.test_extensions import (
    SESSION,
    SETTINGS,
    SITE,
    DiskLikeStore,
    FakeBrowser,
    _commands,
    jar,
)

LOGIN_NS = argparse.Namespace(
    auth_action="login", scheme="session", with_token=False, username=None, flow=None, field=[]
)

FLOW = [{"page": "id.example.com", "name": "push", "do": [{"person": {"say": "Approve"}}]}]


def _settings(**browser: Any) -> dict[str, Any]:
    base = {**SETTINGS["session"]["browser"], "signin_hosts": ["id.example.com"]}
    return {"session": {"browser": {**base, **browser}}}


def test_settings_read_the_flow_and_password_entry() -> None:
    login = BrowserLogin.from_settings(
        _settings(flow=FLOW, password_entry="person")["session"], SITE
    )
    assert login is not None
    assert login.flow[0].name == "push"
    assert login.person_types_password
    plain = BrowserLogin.from_settings(SETTINGS["session"], SITE)
    assert plain is not None and plain.flow == () and not plain.person_types_password
    with pytest.raises(ConfigError, match="auth browser 'flow'"):
        BrowserLogin.from_settings(_settings(flow={})["session"], SITE)
    with pytest.raises(ConfigError, match="auth browser 'password_entry'"):
        BrowserLogin.from_settings(_settings(password_entry="x")["session"], SITE)


@pytest.mark.parametrize(
    ("browser", "message"),
    [
        ({"cookies": ["t"], "password_entry": "never"}, "auto or person"),
        ({"cookies": ["t"], "flow": {}}, "each with 'page' and 'do'"),
        ({"cookies": ["t"], "flow": [{"page": "x"}]}, "each with 'page' and 'do'"),
    ],
)
def test_the_generator_checks_the_flow_shape(browser: Any, message: str) -> None:
    with pytest.raises(PluginError, match=message):
        _browser_settings("session", browser)
    _browser_settings("session", {"cookies": ["t"], "flow": FLOW, "password_entry": "person"})


def test_a_local_flow_file_adds_steps_and_hosts(tmp_path: Path) -> None:
    login = replace(LOGIN, signin_hosts=("id.example.com",), flow=())
    more = login.with_flow(
        {"flow": FLOW, "signin_hosts": ["sso.corp.test", "id.example.com"]}, "corp.yaml"
    )
    assert more.signin_hosts == ("id.example.com", "sso.corp.test")
    assert [s.name for s in more.flow] == ["push"]
    assert not more.person_types_password
    assert login.with_flow({"password_entry": "person"}, "f").person_types_password
    person = replace(login, password_entry="person")
    assert person.with_flow({"password_entry": "auto"}, "f").person_types_password  # never back
    with pytest.raises(ConfigError, match="corp.yaml allows flow, password_entry"):
        login.with_flow({"cookies": []}, "corp.yaml")
    with pytest.raises(ConfigError, match="'signin_hosts' must list"):
        login.with_flow({"signin_hosts": "x"}, "corp.yaml")


def test_the_flow_file_comes_from_the_environment(tmp_path: Path) -> None:
    good = tmp_path / "flow.yaml"
    good.write_text(
        "signin_hosts: [sso.corp.test]\nflow:\n  - page: sso.corp.test\n    do: [{click: '#go'}]\n",
        encoding="utf-8",
    )

    def session(path: str) -> Any:
        environ = {"XDG_STATE_HOME": str(tmp_path), "ACME_SIGNIN_FLOW": path}
        auth = BrowserAuth(SETTINGS, DiskLikeStore(), "acme", "ACME", environ, SITE)
        return auth.session(SESSION)

    found = session(str(good))
    assert found.login.signin_hosts == ("sso.corp.test",)
    assert found.login.flow[0].page == "sso.corp.test"
    with pytest.raises(ConfigError, match="cannot read the sign-in flow file"):
        session(str(tmp_path / "missing.yaml"))
    bad = tmp_path / "bad.yaml"
    bad.write_text("flow: [\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="invalid JSON or YAML at line 2"):
        session(str(bad))
    listed = tmp_path / "list.yaml"
    listed.write_text("- 1\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="document root must be an object"):
        session(str(listed))
    yes = tmp_path / "yes.yaml"  # YAML 1.2, as in codapact.yaml: `yes` stays a string
    yes.write_text(
        "flow:\n  - page: sso.corp.test\n    do: [{select: {into: '#c', value: yes}}]\n",
        encoding="utf-8",
    )
    assert session(str(yes)).login.flow[0].actions[0].args["value"] == "yes"


def test_capture_lets_a_step_own_the_page_and_stops_for_the_person(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    told: list[str] = []
    waits = BrowserLogin.from_settings(
        _settings(flow=[{"page": "id.example.com", "do": [{"wait": 0.5}]}])["session"], SITE
    )
    assert waits is not None
    login = replace(waits, trace=told.append, username="amy", password="pw")
    fake_playwright(monkeypatch, [[]], land_on="https://id.example.com/login")
    assert playwright_capture(login, tmp_path / "a", True, 0.05, "chromium") == []
    assert "flow step 1: wait 0.5 s for the page" in told
    assert OUTCOMES["password"] not in told  # the built-in handling left the owned page alone
    told.clear()
    person = replace(login, flow=replace(waits, flow=()).with_flow({"flow": FLOW}, "f").flow)
    fake_playwright(monkeypatch, [[]], land_on="https://id.example.com/login")
    assert playwright_capture(person, tmp_path / "b", True, 5.0, "chromium") == []
    assert told[-1] == (
        "stopped: flow push needs the person (hand over to the person until the session); "
        "run auth login"
    )


def test_capture_never_types_the_password_for_the_person(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[BrowserLogin] = []
    launches = fake_playwright(monkeypatch, [jar(tenant_session_token="abc")])
    login = replace(LOGIN, username="amy", password="pw", password_entry="person")
    original = BrowserLogin.password_page

    def spy(self: BrowserLogin, url: str) -> bool:
        seen.append(self)
        return original(self, url)

    monkeypatch.setattr(BrowserLogin, "password_page", spy)
    assert playwright_capture(login, tmp_path, True, 1.0, "chromium")
    assert "service_workers" not in launches[0]  # no password: nothing to guard
    assert all(not s.password for s in seen)


def test_renewal_pauses_a_password_a_flow_step_typed(tmp_path: Path) -> None:
    store = DiskLikeStore()
    calls: list[BrowserLogin] = []

    def capture(login: BrowserLogin, *args: Any) -> list[dict[str, Any]]:
        calls.append(login)
        if len(calls) == 1:
            return jar(tenant_session_token="abc")
        assert login.trace is not None
        login.trace(FLOW_TYPED_NOTE)
        return []

    auth = BrowserAuth(
        SETTINGS,
        store,
        "acme",
        "ACME",
        {"XDG_STATE_HOME": str(tmp_path)},
        SITE,
        capture=capture,
        usernames={"session": "amy"},
    )
    session = auth.session(SESSION)
    assert session is not None
    session.sign_in()
    session.save_password("pw")
    assert session.renew() == f"failed: {FLOW_TYPED_NOTE}"
    assert session.paused() == FLOW_TYPED_NOTE


def test_the_window_passes_questions_and_messages_through(tmp_path: Path) -> None:
    got: list[BrowserLogin] = []

    def capture(login: BrowserLogin, *args: Any) -> list[dict[str, Any]]:
        got.append(login)
        return jar(tenant_session_token="abc")

    auth = BrowserAuth(
        SETTINGS, DiskLikeStore(), "acme", "ACME", {"XDG_STATE_HOME": str(tmp_path)}, SITE
    )
    auth.capture = capture
    session = auth.session(SESSION)
    assert session is not None

    def ask(prompt: str, secret: bool) -> str:
        return "1"

    def tell(text: str) -> None:
        pass

    session.sign_in(ask=ask, tell=tell)
    assert got[0].ask is ask and got[0].tell is tell


def test_auth_login_asks_and_tells_the_person(tmp_path: Path, monkeypatch: Any) -> None:
    store = DiskLikeStore()
    fake = FakeBrowser(jar(tenant_session_token="abc"))
    commands, _ = _commands(tmp_path, store, fake)
    commands.configured = _settings(password_entry="person")
    for provider in commands.chain.providers:
        if isinstance(provider, BrowserAuth):
            provider.configured = commands.configured
    commands.interactive = True
    commands.show_steps = False
    answers = iter(["amy", "4711"])
    commands.prompt = lambda text: next(answers)
    commands.secret_prompt = lambda text: " pin "
    seen: dict[str, Any] = {}

    def sign_in(self: Any, password: str = "", trace: Any = None, **hooks: Any) -> Any:
        seen.update(password=password, **hooks)
        hooks["tell"]("waiting: Approve")
        assert hooks["ask"]("Badge", False) == "4711"
        assert hooks["ask"]("PIN", True) == " pin "  # a secret is kept as typed
        return jar(tenant_session_token="abc")

    from codapact.runtime.browser import BrowserSession

    monkeypatch.setattr(BrowserSession, "sign_in", sign_in)
    result = commands.run(LOGIN_NS)
    assert seen["password"] == ""  # never asked for, never saved
    assert result["password"] == "not saved"
    assert isinstance(commands.err, io.StringIO)
    assert "  waiting: Approve" in commands.err.getvalue()
    commands.interactive = False
    commands.show_steps = True
    seen.clear()

    def quiet(self: Any, password: str = "", trace: Any = None, **hooks: Any) -> Any:
        seen.update(hooks)
        hooks["tell"]("shown by the trace instead")
        return jar(tenant_session_token="abc")

    monkeypatch.setattr(BrowserSession, "sign_in", quiet)
    commands.run(argparse.Namespace(**{**vars(LOGIN_NS), "username": "amy"}))
    assert seen["ask"] is None
    assert "shown by the trace instead" not in commands.err.getvalue()


def test_the_guard_also_checks_secrets_a_flow_adds_later() -> None:
    told: list[str] = []
    login = replace(LOGIN, trace=told.append)  # no password, no username
    secrets: list[str] = []
    context = FakeContext([[]], SITE, False)
    guard_password(context, login, secrets)
    (handle,) = context.routes
    route = FakeRoute("https://evil.test/x", b"pin=0000")
    handle(route)
    assert route.outcome == "continued"  # not a secret yet
    secrets.append("0000")
    route = FakeRoute("https://evil.test/x", b"pin=0000")
    handle(route)
    assert route.outcome == "aborted"
    assert told == ["blocked a request carrying the password to evil.test"]


def test_capture_shares_the_one_password_attempt_with_the_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    told: list[str] = []
    login = BrowserLogin.from_settings(
        _settings(flow=[{"page": "id.example.com", "do": [{"click": "#a"}]}])["session"], SITE
    )
    assert login is not None and login.base_url == SITE
    login = replace(login, trace=told.append, username="amy", password="pw")
    launches = fake_playwright(monkeypatch, [[]], land_on="https://id.example.com/login")

    def poll(self: FlowRun) -> str:
        assert self.protect is not None  # the guard takes the flow's secrets
        self.typed_password = True  # as if a step typed the password
        self.page.retyping = True  # and the page shows an empty password box again
        return "owned"

    monkeypatch.setattr(FlowRun, "poll", poll)
    assert playwright_capture(login, tmp_path, True, 1.2, "chromium") == []
    assert ASKED_AGAIN in told
    assert launches[0]["service_workers"] == "block"


def test_person_mode_never_hands_out_a_saved_password(tmp_path: Path) -> None:
    store = DiskLikeStore()
    auth = BrowserAuth(
        _settings(password_entry="person"),
        store,
        "acme",
        "ACME",
        {"XDG_STATE_HOME": str(tmp_path)},
        SITE,
        capture=lambda *a: jar(tenant_session_token="abc"),
        usernames={"session": "amy"},
    )
    session = auth.session(SESSION)
    assert session is not None
    session.sign_in()
    session.save_password("pw")  # saved before the coda switched to person mode
    assert session.password() == ""


def test_person_mode_drops_a_saved_password_from_the_store(tmp_path: Path) -> None:
    store = DiskLikeStore()

    def auth(entry: str) -> Any:
        found = BrowserAuth(
            _settings(password_entry=entry),
            store,
            "acme",
            "ACME",
            {"XDG_STATE_HOME": str(tmp_path)},
            SITE,
            capture=lambda *a: jar(tenant_session_token="abc"),
            usernames={"session": "amy"},
        ).session(SESSION)
        assert found is not None
        return found

    auto = auth("auto")
    auto.sign_in()
    auto.save_password("pw")
    person = auth("person")
    person.save(jar(tenant_session_token="new"))  # a renewal saves new cookies
    person.save_password("again")  # and never keeps a new one either
    assert auth("auto").password() == ""  # switching back needs a new auth login


def test_person_mode_forgets_a_saved_password_even_when_nothing_else_is_saved(
    tmp_path: Path,
) -> None:
    store = DiskLikeStore()

    def auth(entry: str) -> Any:
        found = BrowserAuth(
            _settings(password_entry=entry),
            store,
            "acme",
            "ACME",
            {"XDG_STATE_HOME": str(tmp_path)},
            SITE,
            capture=lambda *a: jar(tenant_session_token="abc"),
            usernames={"session": "amy"},
        ).session(SESSION)
        assert found is not None
        return found

    auto = auth("auto")
    auto.sign_in()
    auto.save_password("pw")
    assert auth("person").password() == ""  # a renewal with unchanged cookies saves nothing
    assert auth("auto").password() == ""
