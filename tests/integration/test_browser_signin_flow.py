"""Declared sign-in steps in a real Chromium (skipped without one, unless CODAPACT_REQUIRE_BROWSER).

A portal page, an email page that moves to the identity provider's password page, and a
"verifying your browser" page the built-in handling cannot read on its own.
"""

from __future__ import annotations

import http.server
import os
import threading
import urllib.parse
from dataclasses import replace
from pathlib import Path
from typing import Any, override

import pytest

from codapact.runtime.browser import BrowserLogin, playwright_capture
from codapact.runtime.errors import AuthError
from codapact.runtime.signin_flow import FLOW_TYPED_NOTE, parse_flow

if not os.environ.get("CODAPACT_REQUIRE_BROWSER"):
    pytest.importorskip("playwright.sync_api")

PAGES = {
    "/portal": '<p>Corporate portal</p><a id=go href="/idp/email">Continue to the app</a>',
    "/idp/email": "<input id=e><button id=next>Next</button><script>"
    "next.onclick = () => { location = '/idp/pw?u=' + encodeURIComponent(e.value); };"
    "</script>",
    "/idp/pw": '<form method=post action="/idp/session"><input type=password id=p name=p>'
    "<button id=s>Sign in</button></form>",
    "/idp/badge": '<form method=post action="/idp/badge"><input id=b name=b>'
    "<button id=ok>Go</button></form>",
    "/idp/verify": "<p>Verifying your browser…</p>"
    "<script>setTimeout(() => { location = '/idp/done'; }, 1200);</script>",
}


class Site(http.server.ThreadingHTTPServer):
    posts: list[tuple[str, str]]


def _serve(after_session: str = "/idp/verify") -> Site:
    class Handler(http.server.BaseHTTPRequestHandler):
        @override
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 (stdlib name)
            pass

        def _redirect(self, where: str, cookie: str = "") -> None:
            self.send_response(302)
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.send_header("Location", where)
            self.end_headers()

        def do_GET(self) -> None:
            path = self.path.split("?")[0]
            if path == "/" and "sid=ok" not in (self.headers.get("Cookie") or ""):
                return self._redirect("/portal")
            if path == "/idp/done":
                return self._redirect("/", "sid=ok; Path=/")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(PAGES.get(path, "home").encode())
            return None

        def do_POST(self) -> None:
            size = int(self.headers.get("Content-Length") or 0)
            server.posts.append((self.path, self.rfile.read(size).decode()))
            self._redirect(after_session if self.path == "/idp/session" else "/idp/verify")

    server = Site(("127.0.0.1", 0), Handler)
    server.posts = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


STEPS = [
    {"page": "127.0.0.1:*/portal", "name": "portal", "do": [{"click": "#go"}]},
    {
        "page": "127.0.0.1:*/idp/email",
        "name": "email",
        "do": [{"fill": {"into": "#e", "value": "{username}"}}, {"click": "#next"}],
    },
    {
        "page": "127.0.0.1:*/idp/pw",
        "name": "password",
        "do": [{"fill": {"into": "#p", "value": "{password}"}}, {"click": "#s"}],
    },
    {"page": "127.0.0.1:*/idp/verify", "name": "verify", "do": [{"wait": 5}]},
]


def _login(site: Site, steps: list[dict[str, Any]], told: list[str]) -> BrowserLogin:
    login = BrowserLogin(
        f"http://127.0.0.1:{site.server_port}/",
        ("sid",),
        domain="127.0.0.1",
        username="amy@corp.test",
        trace=told.append,
        flow=parse_flow(steps),
    )
    return replace(login, password="s3cret pw")


def _capture(login: BrowserLogin, where: Path, headless: bool = True) -> list[Any] | None:
    try:
        return playwright_capture(login, where, headless, 12.0 if headless else 30.0, "chromium")
    except AuthError as error:
        if "could not start a browser" not in str(error) or os.environ.get(
            "CODAPACT_REQUIRE_BROWSER"
        ):
            raise
        return None


def test_a_flow_passes_a_portal_an_sso_hop_and_a_browser_check(tmp_path: Path) -> None:
    site = _serve()
    told: list[str] = []
    try:
        found = _capture(_login(site, STEPS, told), tmp_path / "a")
        if found is None:
            pytest.skip("no browser")
        assert [c["name"] for c in found] == ["sid"]
        assert site.posts == [("/idp/session", "p=s3cret+pw")]
        assert FLOW_TYPED_NOTE in told
        assert f"flow password: on 127.0.0.1:{site.server_port}/idp/pw" in told
        assert "flow verify: wait 5 s for the page" in told
    finally:
        site.shutdown()


def test_a_person_step_stops_a_renewal_before_anything_is_typed(tmp_path: Path) -> None:
    steps = [
        *STEPS[:2],
        {
            "page": "127.0.0.1:*/idp/pw",
            "name": "push",
            "do": [{"person": {"say": "Approve the push", "until": {"gone": "#p"}}}],
        },
    ]
    site = _serve()
    told: list[str] = []
    try:
        found = _capture(_login(site, steps, told), tmp_path / "b")
        if found is None:
            pytest.skip("no browser")
        assert found == []
        assert site.posts == []  # the built-in handling did not type into the owned page
        assert told[-1] == (
            "stopped: flow push needs the person (hand over to the person until no #p); "
            "run auth login"
        )
    finally:
        site.shutdown()


def test_password_entry_person_never_types_the_password(tmp_path: Path) -> None:
    site = _serve()
    told: list[str] = []
    login = replace(_login(site, STEPS, told), password_entry="person")
    try:
        found = _capture(login, tmp_path / "c")
        if found is None:
            pytest.skip("no browser")
        assert found == []
        assert site.posts == []
        assert FLOW_TYPED_NOTE not in told
        assert told[-1].startswith("stopped: flow password needs the person (no saved password")
    finally:
        site.shutdown()


def test_the_window_asks_the_person_and_fills_the_answer(tmp_path: Path) -> None:
    """Needs a display (skipped without one): ``xvfb-run pytest`` on Linux."""
    steps = [
        {"page": "127.0.0.1:*/portal", "do": [{"goto": "{base_url}/idp/badge"}]},
        {
            "page": "127.0.0.1:*/idp/badge",
            "do": [
                {"ask": {"prompt": "Badge number", "into": "#b"}},
                {"click": "#ok"},
            ],
        },
        STEPS[3],
    ]
    site = _serve()
    told: list[str] = []
    asked: list[tuple[str, bool]] = []

    def ask(prompt: str, secret: bool) -> str:
        asked.append((prompt, secret))
        return "4711"

    login = replace(_login(site, steps, told), ask=ask)
    try:
        found = _capture(login, tmp_path / "d", headless=False)
        if found is None:
            pytest.skip("no display for a browser window")
        assert [c["name"] for c in found] == ["sid"]
        assert asked == [("Badge number", False)]
        assert site.posts == [("/idp/badge", urllib.parse.urlencode({"b": "4711"}))]
    finally:
        site.shutdown()
