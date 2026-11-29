"""Declared sign-in steps: settings, and each action against a fake page."""

from __future__ import annotations

import types
from collections.abc import Callable
from dataclasses import replace
from typing import Any
from urllib.parse import urlsplit

import pytest

from codapact.core.errors import ConfigError
from codapact.runtime.browser import BrowserLogin
from codapact.runtime.signin_flow import (
    ACTIONS,
    CONNECTED_SCRIPT,
    FLOW_TYPED_NOTE,
    FlowRun,
    parse_action,
    parse_flow,
    parse_password_entry,
    register_action,
    url_matches,
)

LOGIN = replace(
    BrowserLogin(
        "https://app.example.com/start",
        ("sid",),
        domain="app.example.com",
        signin_hosts=("id.example.com", "portal.example.com"),
        username="amy@corp.test",
    ),
    password="s3cret",
)


class FakeError(Exception):
    pass


class Box:
    def __init__(self, page: Page, selector: str) -> None:
        self.page = page
        self.selector = selector

    def _act(self, what: str, *args: Any) -> None:
        if self.selector in self.page.broken:
            raise FakeError(self.page.broken[self.selector])
        self.page.done.append((what, self.selector, *args))
        then = self.page.after.get((what, self.selector))
        if then:
            then()

    def is_visible(self) -> bool:
        if self.selector == "!boom":
            raise FakeError("detached")
        return self.selector in self.page.visible

    def click(self, timeout: int) -> None:
        assert timeout >= 1
        self._act("click")

    def fill(self, value: str, timeout: int) -> None:
        self._act("fill", value)

    def focus(self, timeout: int = 0) -> None:
        self._act("focus")

    def select_option(self, value: str, timeout: int) -> None:
        self._act("select", value)

    def press(self, key: str, timeout: int) -> None:
        self._act("press", key)

    def element_handle(self, timeout: int) -> Any:
        if self.selector in self.page.missing:
            return None
        return Handle(self.page, self.selector)


class Handle(Box):
    """The element the checks ran on (what ``fill`` types into)."""

    def owner_frame(self) -> Any:
        return self.page.frames.get(self.selector, self.page.main_frame)

    def evaluate(self, script: str) -> Any:
        if script == CONNECTED_SCRIPT:
            return self.selector not in self.page.detached
        assert script.startswith("(el) =>")
        return self.page.fields.get(self.selector, {"type": "text", "dest": "", "method": ""})


class Page:
    def __init__(self, url: str) -> None:
        self.url = url
        self.visible: set[str] = set()
        self.fields: dict[str, Any] = {}
        self.broken: dict[str, str] = {}
        self.missing: set[str] = set()
        self.main_frame = types.SimpleNamespace(url=url)
        self.frames: dict[str, Any] = {}  # selectors inside an embedded page
        self.detached: set[str] = set()
        self.done: list[tuple[Any, ...]] = []
        self.after: dict[tuple[str, str], Callable[[], None]] = {}
        self.now = 0.0
        self.ticks: list[Callable[[float], None]] = []
        self.keyboard = types.SimpleNamespace(press=lambda key: self.done.append(("key", key)))

    def locator(self, selector: str) -> Any:
        return types.SimpleNamespace(first=Box(self, selector))

    def goto(self, url: str, timeout: int) -> None:
        self.done.append(("goto", url))
        self.url = url

    def wait_for_timeout(self, ms: int) -> None:
        assert ms > 0
        self.now += ms / 1000
        for tick in self.ticks:
            tick(self.now)


class Context:
    def __init__(self) -> None:
        self.jar: list[dict[str, Any]] = []

    def cookies(self, url: str = "") -> list[dict[str, Any]]:
        """Like Playwright: only the cookies the browser would send to ``url``."""
        host = urlsplit(url).hostname or ""
        return [c for c in self.jar if not url or _sent(host, str(c.get("domain") or ""))]


def _sent(host: str, domain: str) -> bool:
    # a leading dot covers subdomains; without one the cookie is host-only
    if domain.startswith("."):
        return host == domain[1:] or host.endswith(domain)
    return host == domain


def run(
    steps: list[Any],
    url: str = "https://id.example.com/login",
    *,
    window: bool = False,
    login: BrowserLogin = LOGIN,
    **options: Any,
) -> tuple[FlowRun, Page, list[str]]:
    page = Page(url)
    told: list[str] = []
    options.setdefault("protect", lambda secret: None)
    flow = FlowRun(
        parse_flow(steps),
        login,
        page,
        Context(),
        FakeError,
        window=window,
        trace=told.append,
        clock=lambda: page.now,
        **options,
    )
    return flow, page, told


# settings ----------------------------------------------------------------------------


def test_a_flow_reads_steps_and_actions() -> None:
    steps = parse_flow(
        [
            {
                "page": "ID.example.com/login*",
                "name": "idp",
                "when": "#email",
                "repeat": 2,
                "do": [
                    {"fill": {"into": "#email", "value": "{username}"}},
                    {"click": "#next", "optional": True, "timeout": 30},
                    {"wait_for": {"url": "id.example.com/password"}},
                    {"person": {"say": "Approve it", "until": {"cookie": "sid"}}},
                    {"person": {"say": "Finish"}},
                    {"wait": 2.5},
                    {"press": {"key": "Enter"}},
                    {"goto": "{base_url}/sso"},
                    {"ask": {"prompt": "PIN", "into": "#pin", "secret": True}},
                    {"select": {"into": "#tenant", "value": "acme"}},
                ],
            }
        ]
    )
    (step,) = steps
    assert (step.page, step.name, step.when, step.repeat) == (
        "id.example.com/login*",
        "idp",
        "#email",
        2,
    )
    assert step.actions[1].optional and step.actions[1].timeout == 30
    assert step.actions[3].args == {"say": "Approve it", "until": {"cookie": ["sid"]}}
    assert step.actions[4].args["until"] == {}
    assert step.actions[5].args == {"seconds": 2.5}
    assert parse_flow(None) == ()
    assert parse_password_entry(None) == "auto"
    assert parse_password_entry("person") == "person"


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ({}, "must list sign-in steps"),
        (["x"], r"flow\[0\] must be a mapping"),
        ([{"page": "a", "do": [{"click": "#a"}], "x": 1}], "allows"),
        ([{"page": "a"}], "needs do"),
        ([{"page": "https://a/b", "do": [{"click": "#a"}]}], "without scheme"),
        ([{"page": "a/b?c", "do": [{"click": "#a"}]}], "without scheme"),
        ([{"page": " ", "do": [{"click": "#a"}]}], "page must be a non-empty string"),
        ([{"page": "a", "do": []}], "do must list actions"),
        ([{"page": "a", "do": [{"click": "#a"}], "repeat": 0}], "repeat"),
        ([{"page": "a", "do": [{"click": "#a"}], "repeat": True}], "repeat"),
        ([{"page": "a", "do": ["click"]}], r"must be a mapping such as"),
        ([{"page": "a", "do": [{"click": "#a", "fill": {}}]}], "exactly one of"),
        ([{"page": "a", "do": [{"jump": "#a"}]}], "exactly one of"),
        ([{"page": "a", "do": [{"click": "#a", "optional": "yes"}]}], "optional"),
        ([{"page": "a", "do": [{"click": "#a", "timeout": 0}]}], "timeout"),
        ([{"page": "a", "do": [{"click": "#a", "timeout": True}]}], "timeout"),
        ([{"page": "a", "do": [{"fill": {"into": "#a", "value": 1}}]}], "value must be a string"),
        ([{"page": "a", "do": [{"fill": {"into": "#a", "value": "x{password}"}}]}], "whole value"),
        ([{"page": "a", "do": [{"fill": "#a"}]}], "fill must be a mapping"),
        ([{"page": "a", "do": [{"fill": {"into": "#a"}}]}], "needs value"),
        ([{"page": "a", "do": [{"wait_for": {}}]}], "exactly one of selector"),
        ([{"page": "a", "do": [{"wait_for": {"cookie": "s"}}]}], "allows gone"),
        ([{"page": "a", "do": [{"person": {"say": "x", "until": {"cookie": [1]}}}]}], "cookie"),
        ([{"page": "a", "do": [{"wait": 0}]}], "seconds from 0 to 60"),
        ([{"page": "a", "do": [{"wait": 61}]}], "seconds from 0 to 60"),
        ([{"page": "a", "do": [{"wait": True}]}], "seconds from 0 to 60"),
        ([{"page": "a", "do": [{"goto": "evil.test"}]}], "must be a URL"),
        ([{"page": "a", "do": [{"ask": {"prompt": "p", "into": "#a", "secret": 1}}]}], "secret"),
    ],
)
def test_a_flow_rejects_bad_settings(raw: Any, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_flow(raw)


def test_password_entry_is_auto_or_person() -> None:
    with pytest.raises(ConfigError, match="auto, person"):
        parse_password_entry("never")


def test_actions_can_be_registered_once() -> None:
    def parse(value: object, where: str) -> dict[str, Any]:
        return {"code": value}

    def act(flow: FlowRun, args: Any, timeout: float) -> None:
        flow.page.done.append(("totp", args["code"]))

    register_action("totp_test", parse, act)
    try:
        with pytest.raises(ValueError, match="already exists"):
            register_action("totp_test", parse, act)
        with pytest.raises(ValueError, match="already exists"):
            register_action("timeout", parse, act)
        assert parse_action({"totp_test": "123"}, "x").args == {"code": "123"}
        flow, page, told = run([{"page": "id.example.com", "do": [{"totp_test": "1"}]}])
        assert flow.poll() == "owned"
        assert page.done == [("totp", "1")]
        assert "flow step 1: totp_test" in told
    finally:
        ACTIONS.pop("totp_test")


def test_url_globs_match_the_host_and_path() -> None:
    assert url_matches("id.example.com", "https://ID.example.com/any/path?q=1")
    assert url_matches("id.example.com/login*", "https://id.example.com/login/x")
    assert not url_matches("id.example.com/login", "https://id.example.com/other")
    assert url_matches("127.0.0.1:*/portal", "http://127.0.0.1:8080/portal")
    assert url_matches("*.example.com", "https://id.example.com")


# running -----------------------------------------------------------------------------


def test_only_matching_trusted_pages_with_the_when_selector_run_a_step() -> None:
    flow, page, told = run([{"page": "evil.test", "do": [{"click": "#a"}]}], "https://evil.test/")
    assert flow.poll() is None
    assert told == [
        "flow step 1: evil.test/ is not a trusted sign-in page (add its host to signin_hosts)"
    ]
    flow, page, told = run([{"page": "id.example.com", "when": "#a", "do": [{"click": "#a"}]}])
    assert flow.poll() is None
    assert flow.poll() is None
    page.visible.add("#a")
    assert flow.poll() == "owned"
    assert flow.poll() == "owned"  # once per page: the page is left alone after
    assert page.done == [("click", "#a")]
    flow, page, told = run([{"page": "other.example.com", "do": [{"click": "#a"}]}])
    assert flow.poll() is None
    flow, page, told = run([{"page": "id.example.com", "when": "!boom", "do": [{"click": "#a"}]}])
    assert flow.poll() is None


def test_repeat_runs_a_step_again_on_the_same_page() -> None:
    flow, page, _ = run([{"page": "id.example.com", "repeat": 2, "do": [{"click": "#a"}]}])
    assert [flow.poll(), flow.poll(), flow.poll()] == ["owned"] * 3
    assert page.done == [("click", "#a"), ("click", "#a")]


def test_a_step_ends_when_the_page_moves_on() -> None:
    steps = [
        {
            "page": "id.example.com/email",
            "do": [
                {"fill": {"into": "#e", "value": "{username}"}},
                {"click": "#next"},
                {"click": "#x"},
            ],
        },
        {"page": "sso.example.com", "do": [{"click": "#y"}]},
    ]
    flow, page, told = run(steps, "https://id.example.com/email")

    def leave() -> None:
        page.url = "https://sso.example.com/saml"

    page.after[("click", "#next")] = leave
    assert flow.poll() == "owned"
    assert page.done == [("fill", "#e", "amy@corp.test"), ("click", "#next")]
    assert told[-1] == "flow step 1: moved on to sso.example.com/saml"
    assert flow.poll() is None  # sso.example.com is not trusted: noted, not run
    assert told[-1].startswith("flow step 2: sso.example.com/saml is not a trusted")
    assert ("click", "#y") not in page.done


def test_actions_click_select_press_goto_and_wait() -> None:
    steps = [
        {
            "page": "portal.example.com",
            "name": "portal",
            "do": [
                {"select": {"into": "#t", "value": "acme"}},
                {"press": {"key": "Tab", "into": "#t"}},
                {"press": {"key": "Enter"}},
                {"wait": 1},
                {"wait_for": {"selector": "#go"}},
                {"goto": "{base_url}/sso?from={login_url}"},
            ],
        }
    ]
    flow, page, told = run(steps, "https://portal.example.com/")
    page.visible.add("#go")
    assert flow.poll() == "owned"
    assert page.done == [
        ("select", "#t", "acme"),
        ("press", "#t", "Tab"),
        ("key", "Enter"),
        ("goto", "https://app.example.com/sso?from=https://app.example.com/start"),
    ]
    assert page.now == pytest.approx(1.0)
    assert told[1:] == [
        "flow portal: select an option in #t",
        "flow portal: press Tab",
        "flow portal: press Enter",
        "flow portal: wait 1 s for the page",
        "flow portal: wait for #go",
        "flow portal: open {base_url}/sso",  # never a query (it may carry a token)
    ]


def test_goto_stays_on_trusted_pages() -> None:
    flow, page, told = run([{"page": "id.example.com", "do": [{"goto": "https://evil.test/x"}]}])
    assert (
        flow.poll() == "stopped: flow step 1 could not open https://evil.test/x "
        "(evil.test/x is not a trusted sign-in page)"
    )


def test_a_wait_ends_early_once_signed_in_and_at_the_deadline() -> None:
    flow, page, _ = run(
        [{"page": "id.example.com", "do": [{"wait": 30}]}], session=lambda: page.now >= 2
    )
    assert flow.poll() == "owned"
    assert page.now == pytest.approx(2.0)
    flow, page, told = run([{"page": "id.example.com", "do": [{"wait": 30}]}], deadline=1.0)
    assert (
        flow.poll() == "stopped: flow step 1 could not wait 30 s for the page (timed out after 1 s)"
    )
    assert page.now == pytest.approx(1.0)
    flow, page, told = run([{"page": "id.example.com", "do": [{"wait": 30, "timeout": 2}]}])
    assert str(flow.poll()).startswith("stopped:")  # the action's own limit, not the sign-in's
    assert page.now == pytest.approx(2.0)
    flow, page, told = run([{"page": "id.example.com", "do": [{"wait": 30}, {"click": "#x"}]}])
    page.ticks.append(
        lambda now: setattr(page, "url", "https://other.example.com/") if now >= 1 else None
    )
    assert flow.poll() == "owned"
    assert told[-1] == "flow step 1: moved on to other.example.com/"
    assert ("click", "#x") not in page.done


def test_waits_for_conditions_and_times_out() -> None:
    steps = [
        {
            "page": "id.example.com",
            "do": [
                {"wait_for": {"gone": "#spinner"}},
                {"wait_for": {"url": "id.example.com/done"}, "timeout": 2},
            ],
        }
    ]
    flow, page, told = run(steps)
    page.visible.add("#spinner")
    page.ticks.append(lambda now: page.visible.discard("#spinner") if now >= 1 else None)
    assert (
        flow.poll()
        == "stopped: flow step 1 could not wait for page id.example.com/done (timed out after 2 s)"
    )
    flow, page, told = run(steps, window=True)
    assert flow.poll() == "owned"
    assert (
        told[-1] == "waiting: flow step 1 could not wait for page id.example.com/done "
        "(timed out after 2 s): finish in the window"
    )


def test_optional_actions_and_page_errors() -> None:
    steps = [
        {
            "page": "id.example.com",
            "do": [
                {"click": "#cookie-banner", "optional": True},
                {"click": "#quiet", "optional": True},
                {"click": "#next"},
            ],
        }
    ]
    flow, page, told = run(steps)
    page.broken["#cookie-banner"] = "Timeout 10000ms exceeded.\ncall log"
    page.broken["#quiet"] = ""
    assert flow.poll() == "owned"
    assert told[2] == "flow step 1: skipped optional action 1 (Timeout 10000ms exceeded.)"
    assert told[4] == "flow step 1: skipped optional action 2 (FakeError)"
    assert page.done == [("click", "#next")]


def test_person_steps_hand_over_in_a_window_and_stop_without_one() -> None:
    steps = [
        {
            "page": "id.example.com",
            "name": "push",
            "do": [
                {
                    "person": {"say": "Approve the push on your phone", "until": {"gone": "#push"}},
                    "timeout": 60,
                }
            ],
        }
    ]
    flow, page, told = run(steps)
    assert (
        flow.poll() == "stopped: flow push needs the person "
        "(hand over to the person until no #push); run auth login"
    )
    shown: list[str] = []
    flow, page, told = run(steps, window=True, tell=shown.append)
    page.visible.add("#push")
    page.ticks.append(lambda now: page.visible.discard("#push") if now >= 3 else None)
    assert flow.poll() == "owned"
    assert shown == ["waiting: Approve the push on your phone"]
    assert "waiting: Approve the push on your phone" in told
    assert page.now == pytest.approx(3.0)
    # without a condition it waits for the session (and a trace-only run still says it)
    flow, page, told = run(
        [{"page": "id.example.com", "do": [{"person": {"say": "Use your passkey"}}]}],
        window=True,
        session=lambda: page.now >= 1,
    )
    assert flow.poll() == "owned"
    assert "waiting: Use your passkey" in told
    flow, page, told = run(
        [
            {
                "page": "id.example.com",
                "do": [{"person": {"say": "Tap", "until": {"cookie": "sid"}}}],
            }
        ],
        window=True,
    )
    flow.context.jar = [{"name": "sid", "domain": "id.example.com"}]
    assert flow.poll() == "owned"
    assert "flow step 1: hand over to the person until cookie sid" in told


def test_conditions_on_cookies_and_selectors() -> None:
    flow, page, _ = run([])
    flow.context.jar = [
        {"name": "sid", "domain": ".example.com"},
        {"name": "xsrf", "domain": "id.example.com"},
        {"name": "other", "domain": "portal.example.com"},  # another site's cookie
        {"name": "other", "domain": "notexample.com"},
    ]
    assert flow.holds({"cookie": ["sid", "xsrf"]})
    assert not flow.holds({"cookie": ["sid", "other"]})
    page.visible.add("#a")
    assert flow.holds({"selector": "#a"}) and not flow.holds({"gone": "#a"})
    assert not flow.holds({})


def test_ask_fills_the_answer_once_and_needs_a_terminal() -> None:
    asked: list[tuple[str, bool]] = []

    def ask(prompt: str, secret: bool) -> str:
        asked.append((prompt, secret))
        return "4711"

    steps = [
        {
            "page": "id.example.com",
            "repeat": 2,
            "do": [{"ask": {"prompt": "Badge", "into": "#b"}}],
        }
    ]
    flow, page, told = run(steps, window=True, ask=ask)
    assert flow.poll() == flow.poll() == "owned"
    assert asked == [("Badge", False)]  # asked once per sign-in
    assert page.done == [("fill", "#b", "4711"), ("fill", "#b", "4711")]
    assert "flow step 1: ask for Badge" in told
    flow, page, told = run(steps, window=True)
    assert flow.poll() == "owned"
    assert told[-1] == "waiting: asks for Badge, and there is no terminal: finish in the window"
    flow, page, told = run(steps, window=True, ask=lambda p, s: "")
    assert flow.poll() == "owned"
    assert (
        told[-1]
        == "waiting: flow step 1 could not ask for Badge (no Badge given): finish in the window"
    )
    flow, page, told = run(steps)
    assert flow.poll() == "stopped: flow step 1 needs the person (ask for Badge); run auth login"


def test_secret_answers_go_only_to_forms_that_post_to_trusted_https_pages() -> None:
    steps = [
        {
            "page": "*.example.com",
            "do": [{"ask": {"prompt": "PIN", "into": "#pin", "secret": True}}],
        }
    ]
    cases = [
        (
            "https://id.example.com/",
            {"type": "password", "dest": "/verify", "method": "post"},
            "owned",
        ),
        ("https://id.example.com/", {"type": "password", "dest": "", "method": ""}, "owned"),
        (
            "https://id.example.com/",
            {"type": "password", "dest": "https://evil.test/", "method": "post"},
            "untrusted page",
        ),
        (
            "https://id.example.com/",
            {"type": "password", "dest": "/verify", "method": "get"},
            "untrusted page",
        ),
        ("https://id.example.com/", None, "owned"),
    ]
    for url, field, expect in cases:
        guarded: list[str] = []
        flow, page, told = run(
            steps, url, window=True, ask=lambda p, s: "0000", protect=guarded.append
        )
        page.fields["#pin"] = field
        assert flow.poll() == "owned"
        if expect == "owned":
            assert ("fill", "#pin", "0000") in page.done
            assert guarded == ["0000"]  # the request guard knows it before it is typed
        else:
            assert expect in told[-1] and guarded == []
    plain = replace(LOGIN, login_url="http://app.example.com/", domain="app.example.com")
    flow, page, told = run(
        steps, "http://app.example.com/x", window=True, login=plain, ask=lambda p, s: "0"
    )
    assert flow.poll() == "owned"
    assert "not an HTTPS trusted sign-in page" in told[-1]
    flow, page, told = run(steps, window=True, ask=lambda p, s: "0", protect=None)
    assert flow.poll() == "owned"
    assert "secrets are typed only with the request guard on" in told[-1]


def test_the_password_is_typed_only_into_a_password_box() -> None:
    steps = [{"page": "id.example.com", "do": [{"fill": {"into": "#p", "value": "{password}"}}]}]
    flow, page, told = run(steps)
    page.fields["#p"] = {"type": "password", "dest": "/session", "method": "post"}
    assert flow.poll() == "owned"
    assert page.done == [("fill", "#p", "s3cret")]
    assert flow.typed_password and FLOW_TYPED_NOTE in told
    assert "flow step 1: fill #p with the password" in told
    flow, page, told = run(steps)
    page.fields["#p"] = {"type": "text", "dest": "", "method": ""}
    assert (
        flow.poll() == "stopped: flow step 1 could not fill #p with the password "
        "(the password goes only into a password box)"
    )
    assert not flow.typed_password
    flow, page, told = run(steps)
    page.fields["#p"] = "odd"
    assert str(flow.poll()).startswith("stopped:")
    flow, page, told = run(steps)
    page.missing.add("#p")
    assert str(flow.poll()).endswith("(no #p on the page)")
    flow, page, told = run(steps)
    page.fields["#p"] = {"type": "password", "dest": "", "method": ""}
    page.detached.add("#p")  # the form re-rendered after the checks
    assert str(flow.poll()).endswith("(the page changed while it was checked)")
    assert not flow.typed_password and page.done == []


def test_the_password_is_typed_once_per_sign_in() -> None:
    steps = [
        {
            "page": "id.example.com",
            "repeat": 2,
            "do": [{"fill": {"into": "#p", "value": "{password}"}}, {"click": "#go"}],
        }
    ]
    flow, page, told = run(steps, window=True)
    page.fields["#p"] = {"type": "password", "dest": "", "method": ""}
    assert flow.poll() == flow.poll() == "owned"
    assert page.done == [("fill", "#p", "s3cret"), ("click", "#go"), ("focus", "#p")]
    assert told[-1] == "waiting: type the password again: finish in the window"
    flow, page, told = run(steps)
    flow.typed_password = True  # the built-in handling typed it
    assert flow.poll() == (
        "stopped: flow step 1 needs the person (the password was already typed once); "
        "run auth login"
    )


def test_without_a_saved_password_the_person_types_it() -> None:
    fill: dict[str, Any] = {"fill": {"into": "#p", "value": "{password}"}}
    steps = [{"page": "id.example.com", "do": [fill, {"click": "#submit"}]}]
    nopw = replace(LOGIN, password="")
    shown: list[str] = []
    flow, page, told = run(steps, window=True, login=nopw, tell=shown.append)
    page.fields["#p"] = {"type": "password", "dest": "", "method": ""}
    assert flow.poll() == "owned"
    assert page.done == [("focus", "#p")]  # the step stops: nothing submits for the person
    assert shown == ["waiting: type the password: finish in the window"]
    assert flow.poll() == "owned" and page.done == [("focus", "#p")]  # still the person's
    # a box that is no password box, or a form that sends it in its URL: no prompt to type
    for field in (
        {"type": "text", "dest": "", "method": ""},
        {"type": "password", "dest": "/s", "method": "get"},
    ):
        flow, page, told = run(steps, window=True, login=nopw, tell=shown.append)
        page.fields["#p"] = field
        assert flow.poll() == "owned"
        assert page.done == []
        assert told[-1].startswith("waiting: flow step 1 could not fill #p with the password (")
    flow, page, told = run(steps, login=nopw)
    assert (
        flow.poll() == "stopped: flow step 1 needs the person (no saved password); run auth login"
    )


def test_usernames_and_text() -> None:
    steps = [
        {
            "page": "id.example.com",
            "do": [
                {"fill": {"into": "#u", "value": "{username}"}},
                {"fill": {"into": "#t", "value": "{base_url}/x"}},
            ],
        }
    ]
    flow, page, told = run(steps)
    assert flow.poll() == "owned"
    assert page.done == [
        ("fill", "#u", "amy@corp.test"),
        ("fill", "#t", "https://app.example.com/x"),
    ]
    assert "flow step 1: fill #t with text" in told
    flow, page, told = run(steps, login=replace(LOGIN, username=""))
    assert (
        flow.poll()
        == "stopped: flow step 1 could not fill #u with the username (no username is set "
        "(auth login --username))"
    )


def test_a_fill_notices_the_page_changing_under_it() -> None:
    flow, page, told = run(
        [{"page": "id.example.com", "do": [{"fill": {"into": "#u", "value": "x"}}]}]
    )

    def swap() -> None:
        page.url = "https://id.example.com/other"

    page.after[("fill", "#u")] = swap  # the box's own handler moved the page on
    assert flow.poll() == "owned"
    assert told[-1] == "flow step 1: moved on to id.example.com/other"


def test_actions_get_no_more_time_than_the_sign_in_has_left() -> None:
    flow, page, _ = run([], deadline=5.0)
    assert flow._timeout(10) == 5.0
    page.now = 9.0
    assert flow._timeout(10) == 0.0
    assert (
        flow.resolve("{base_url}|{login_url}")
        == "https://app.example.com|https://app.example.com/start"
    )


def test_a_flow_runs_without_a_trace_or_a_session_check() -> None:
    page = Page("https://id.example.com/")
    steps = parse_flow([{"page": "id.example.com", "do": [{"wait": 1}]}])
    flow = FlowRun(steps, LOGIN, page, Context(), FakeError, clock=lambda: page.now)
    assert flow.poll() == "owned"
    assert not flow.signed_in()


def test_later_steps_run_once_an_earlier_one_is_done() -> None:
    steps = [
        {"page": "portal.example.com", "do": [{"click": "#reveal"}]},
        {"page": "portal.example.com", "when": "#continue", "do": [{"click": "#continue"}]},
    ]
    flow, page, _ = run(steps, "https://portal.example.com/")
    page.after[("click", "#reveal")] = lambda: page.visible.add("#continue")
    assert [flow.poll(), flow.poll(), flow.poll()] == ["owned"] * 3
    assert page.done == [("click", "#reveal"), ("click", "#continue")]


def test_a_wait_gives_the_page_back_when_it_moves_or_the_session_arrives() -> None:
    steps = [
        {
            "page": "id.example.com",
            "do": [{"wait_for": {"selector": "#never"}, "timeout": 60}, {"click": "#x"}],
        }
    ]
    flow, page, told = run(steps)
    page.ticks.append(
        lambda now: setattr(page, "url", "https://sso.example.com/") if now >= 1 else None
    )
    assert flow.poll() == "owned"
    assert told[-1] == "flow step 1: moved on to sso.example.com/"
    flow, page, told = run(steps, session=lambda: page.now >= 2)
    assert flow.poll() == "owned"
    assert told[-1] == "flow step 1: signed in"
    assert page.now == pytest.approx(2.0)


def test_an_answer_is_not_typed_into_a_page_that_moved_during_the_question() -> None:
    steps = [{"page": "*.example.com", "do": [{"ask": {"prompt": "Badge", "into": "#b"}}]}]

    def ask_and_move(url: str) -> Callable[[str, bool], str]:
        def ask(prompt: str, secret: bool) -> str:
            page.url = url
            return "1"

        return ask

    flow, page, told = run(steps, window=True)
    flow.ask = ask_and_move("https://id.example.com/other")
    assert flow.poll() == "owned"
    assert told[-1].endswith("(the page changed while the answer was typed): finish in the window")
    flow, page, told = run(steps, window=True)
    flow.ask = ask_and_move("https://evil.test/")
    assert flow.poll() == "owned"
    assert told[-1] == "flow step 1: moved on to evil.test/"
    assert page.done == []


def test_globs_match_the_host_and_the_path_apart() -> None:
    assert url_matches("id.example.com/Login*", "https://ID.EXAMPLE.com/Login/x")
    assert not url_matches("id.example.com/login", "https://id.example.com/Login")
    assert not url_matches("*.example.com/x", "https://evil.test/a.example.com/x")
    (step,) = parse_flow([{"page": "ID.Example.com/Login", "do": [{"click": "#a"}]}])
    assert step.page == "id.example.com/Login"


def test_base_url_comes_from_the_settings() -> None:
    flow, _, _ = run([], login=replace(LOGIN, base_url="https://app.example.com/tenant"))
    assert flow.resolve("{base_url}/go") == "https://app.example.com/tenant/go"


def test_default_timeouts_fit_each_action() -> None:
    assert parse_action({"click": "#a"}, "x").timeout == 10
    assert parse_action({"wait": 45}, "x").timeout == 45
    assert parse_action({"person": {"say": "Tap"}}, "x").timeout == 300
    assert parse_action({"ask": {"prompt": "P", "into": "#p"}, "timeout": 5}, "x").timeout == 5


def test_the_documented_example_parses_and_its_pages_are_trusted() -> None:
    import yaml

    from tests.support import ROOT

    text = (ROOT / "docs" / "configuration.md").read_text("utf-8")
    block = text[text.index("#### Declared sign-in steps") :]
    body = block[block.index("```yaml") + 7 : block.index("```", block.index("```yaml") + 7)]
    raw = yaml.safe_load(body)["browser"]
    steps = parse_flow(raw["flow"])
    hosts = set(raw["signin_hosts"])
    assert all(step.page.split("/")[0] in hosts for step in steps)
    assert steps[2].actions[0].timeout == 120


def test_a_box_in_an_embedded_page_must_be_trusted_too() -> None:
    steps = [
        {
            "page": "id.example.com",
            "do": [
                {"fill": {"into": "#u", "value": "{username}"}},
                {"fill": {"into": "#p", "value": "{password}"}},
            ],
        }
    ]
    flow, page, told = run(steps)
    page.frames["#u"] = types.SimpleNamespace(url="https://id.example.com/frame")
    page.frames["#p"] = types.SimpleNamespace(url="https://evil.test/frame")
    page.fields["#p"] = {"type": "password", "dest": "", "method": ""}
    assert flow.poll() == (
        "stopped: flow step 1 could not fill #p with the password "
        "(the box is in an embedded page that is not trusted)"
    )
    assert page.done == [("fill", "#u", "amy@corp.test")]
    flow, page, told = run(steps)
    page.frames["#u"] = None  # detached from any page
    assert str(flow.poll()).endswith("(the box is in an embedded page that is not trusted)")


def test_answers_belong_to_the_action_and_site_that_asked() -> None:
    steps = [
        {"page": "portal.example.com", "do": [{"ask": {"prompt": "Code", "into": "#c"}}]},
        {
            "page": "id.example.com",
            "do": [{"ask": {"prompt": "Code", "into": "#c", "secret": True}}],
        },
    ]
    answers = iter(["portal-code", "idp-code"])
    asked: list[tuple[str, bool]] = []

    def ask(prompt: str, secret: bool) -> str:
        asked.append((prompt, secret))
        return next(answers)

    flow, page, _ = run(steps, "https://portal.example.com/", window=True, ask=ask)
    assert flow.poll() == "owned"
    page.url = "https://id.example.com/"
    assert flow.poll() == "owned"
    assert asked == [("Code", False), ("Code", True)]
    assert page.done == [("fill", "#c", "portal-code"), ("fill", "#c", "idp-code")]


def test_a_late_answer_is_not_typed() -> None:
    steps = [
        {"page": "id.example.com", "do": [{"ask": {"prompt": "Code", "into": "#c"}, "timeout": 5}]}
    ]
    flow, page, told = run(steps, window=True)

    def slow(prompt: str, secret: bool) -> str:
        page.now += 6
        return "1"

    flow.ask = slow
    assert flow.poll() == "owned"
    assert told[-1].endswith("(the answer came after 5 s): finish in the window")
    assert page.done == []


def test_steps_that_submit_share_the_sign_in_attempts_budget() -> None:
    steps = [{"page": "id.example.com", "repeat": 5, "do": [{"click": "#go"}]}]
    login = replace(LOGIN, sign_in_attempts=2)
    flow, page, told = run(steps, login=login)
    flow.submitted.add("password https://id.example.com/")  # the built-in handling's one
    assert flow.poll() == "owned"
    assert flow.poll() == "stopped: reached sign_in_attempts (the most submissions per renewal)"
    assert page.done == [("click", "#go")]
    flow, page, told = run(steps, login=login, window=True)
    flow.submitted.update({"a", "b"})
    assert flow.poll() == "owned"
    assert told[-1] == "waiting: reached sign_in_attempts: finish signing in in the window"
    waits = [{"page": "id.example.com", "do": [{"wait": 1}]}]  # nothing to submit: not counted
    flow, page, told = run(waits, login=login)
    flow.submitted.update({"a", "b"})
    assert flow.poll() == "owned" and not flow.submitted - {"a", "b"}


def test_a_root_path_matches_only_the_root() -> None:
    assert url_matches("portal.example.com/", "https://portal.example.com/")
    assert not url_matches("portal.example.com/", "https://portal.example.com/login")
    assert url_matches("portal.example.com", "https://portal.example.com/login")


def test_goto_traces_hide_queries_and_user_names() -> None:
    (step,) = parse_flow(
        [
            {
                "page": "id.example.com",
                "do": [{"goto": "https://u:p@sso.example.com/a?token=x#f"}, {"goto": "/next?t=1"}],
            }
        ]
    )
    assert [ACTIONS["goto"].describe(a.args) for a in step.actions] == [
        "open https://sso.example.com/a",
        "open /next",
    ]


def test_the_password_never_goes_into_a_form_naming_another_account() -> None:
    steps = [{"page": "id.example.com", "do": [{"fill": {"into": "#p", "value": "{password}"}}]}]
    flow, page, _ = run(steps)
    page.fields["#p"] = {"type": "password", "dest": "", "method": "", "accounts": ["bob@x"]}
    assert str(flow.poll()).endswith("(the form names another account)")
    assert page.done == [] and not flow.typed_password
    flow, page, _ = run(steps)
    page.fields["#p"] = {
        "type": "password",
        "dest": "",
        "method": "",
        "accounts": ["AMY@corp.test "],
    }
    assert flow.poll() == "owned" and page.done == [("fill", "#p", "s3cret")]


def test_a_handed_over_page_gets_no_more_automated_actions_until_it_moves() -> None:
    steps = [
        {"page": "id.example.com/login", "do": [{"click": "#missing"}]},
        {"page": "id.example.com", "do": [{"click": "#submit"}]},
    ]
    flow, page, _ = run(steps, window=True)
    page.missing.add("#missing")
    assert flow.poll() == flow.poll() == "owned"
    assert page.done == []  # step 2 did not click for the person
    page.url = "https://id.example.com/next"
    assert flow.poll() == "owned" and page.done == [("click", "#submit")]


def test_actions_act_only_on_the_page_the_step_matched() -> None:
    for action in (
        {"click": "#b"},
        {"select": {"into": "#b", "value": "x"}},
        {"press": {"into": "#b", "key": "Enter"}},
    ):
        flow, page, _ = run([{"page": "id.example.com", "do": [action]}])
        page.detached.add("#b")  # an SSO redirect replaced the document during the wait
        assert str(flow.poll()).endswith("(the page changed while it was checked)")
        assert page.done == []


def test_browser_errors_lose_the_query_of_any_url_they_quote() -> None:
    flow, page, told = run([{"page": "id.example.com", "do": [{"click": "#b"}]}])
    page.broken["#b"] = 'net::ERR at https://u:p@id.example.com/cb?token=abc#f "x"\ncall log'
    result = str(flow.poll())
    assert "token" not in result and "u:p" not in result
    assert result.endswith('(net::ERR at https://id.example.com/cb "x")')
