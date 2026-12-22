"""Browser sign-in sessions: cookies from a real browser, used in place of API keys.

For services where API tokens are disabled or unavailable, a person signs in once in a
browser window (SSO, MFA and all), the session cookies are saved in the credential store,
and every request carries them. When the service rejects the session, the same browser
profile signs in again without a window (identity providers keep their own longer-lived
login), so sessions renew until the identity provider asks for the person again.

Declare it in ``codapact.yaml`` on a ``custom`` scheme::

    shape:
      - auth: {schemes: {session: {custom: "Browser sign-in"}}, alternative: true}
    cli:
      auth:
        session:
          browser:
            login_url: "{base_url}/"          # page that ends signed in on the API host
            cookies: [tenant.session.token]   # names that prove the session
            headers: {X-Atlassian-Token: no-check}   # sent with every request (optional)

``<program> auth login --scheme session`` opens the window. Playwright drives the browser
(``pip install codapact[browser]``); it uses an installed Chrome or Edge, or Playwright's
own Chromium. ``<PREFIX>_BROWSER`` picks ``chrome``, ``msedge`` or ``chromium``. The browser
profile lives under ``$XDG_STATE_HOME/<program>/browser/<profile>`` and is removed by
``auth logout``.

Sign-ins the built-in form handling cannot read (an SSO hop after the email, an internal
portal, a question for the person, a browser check, a push or passkey approval) are declared
as steps under ``browser.flow`` (see ``codapact.runtime.signin_flow``);
``password_entry: person`` keeps the password with the person.
"""

from __future__ import annotations

import fnmatch
import importlib
import json
import re
import secrets
import shutil
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, override
from urllib.parse import quote, quote_plus, unquote_plus, urljoin, urlsplit

from codapact.core.errors import ConfigError, ContractError
from codapact.core.structured import parse_data
from codapact.model.api import AuthScheme
from codapact.runtime.abstractions import HttpRequest, HttpResponse
from codapact.runtime.auth import with_headers
from codapact.runtime.errors import AuthError
from codapact.runtime.signin_flow import (
    FLOW_TYPED_NOTE,
    FlowRun,
    Step,
    parse_flow,
    parse_password_entry,
)

BROWSERS = ("chrome", "msedge", "chromium")
INTERACTIVE_TIMEOUT = 300.0
RENEW_TIMEOUT = 45.0
REDIRECTS = (301, 302, 303, 307, 308)
SIGN_IN_WORDS = frozenset(
    {
        "login",
        "log-in",
        "signin",
        "sign-in",
        "sso",
        "saml",
        "oauth",
        "oauth2",
        "openid",
        "authorize",
        "auth",
    }
)
"""Whole host labels or path segments that mark a sign-in page (``authors`` is not one)."""
DEFAULT_PORTS = {"http": 80, "https": 443}
RENEWAL_PASSWORD = "renewal_password"  # noqa: S105 (a field name)
"""The session record field holding the password saved for headless renewal."""
LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})
"""Hosts a saved password may reach over plain HTTP (a local app)."""
RENEWAL_SCOPE = "renewal_scope"
"""The session record field listing where the saved password was approved for."""
LOGIN = "login"
"""Record field: a random id each ``auth login`` gets and its renewals keep."""
RENEWAL_PAUSED = "renewal_paused"
"""The session record field saying why a saved password stopped being typed."""
RENEWAL_USERNAME = "renewal_username"
"""The session record field naming the username that password belongs to."""
RENEWAL_FIELDS = (RENEWAL_PASSWORD, RENEWAL_USERNAME, RENEWAL_SCOPE, RENEWAL_PAUSED)
"""Every session record field of a saved password."""
SIGN_IN_ATTEMPTS = 3
"""Default form submissions per headless renewal: a page that keeps asking is left alone."""
ATTEMPTS_RANGE = "a whole number from 1 to 10"


def _attempts_ok(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 10


_SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


@dataclass(frozen=True, slots=True)
class BrowserLogin:
    """Where to sign in and which cookies make the session."""

    login_url: str
    cookies: tuple[str, ...]
    headers: Mapping[str, str] = field(default_factory=dict)
    domain: str = ""
    """Host the cookies belong to (default: the login URL's host)."""
    signin_hosts: tuple[str, ...] = ()
    """Host globs of the sign-in pages a rejected session redirects to (optional)."""
    username: str = ""
    """Filled into the empty username or email box of trusted sign-in pages (optional)."""
    password: str = field(default="", repr=False)
    """With ``username``, typed into trusted sign-in pages (renewal, or ``auth login``)."""
    sign_in_attempts: int = 3
    """At most this many form submissions per headless renewal (``sign_in_attempts``)."""
    trace: Callable[[str], Any] | None = field(default=None, repr=False, compare=False)
    """Told each step of a sign-in (pages, submissions, why it stopped); never secrets."""
    flow: tuple[Step, ...] = ()
    """Declared steps for pages the built-in handling cannot read (``signin_flow``)."""
    password_entry: str = "auto"  # noqa: S105 (a mode, not a password)
    """``person``: the password is never typed for the person, nor saved for renewal."""
    ask: Callable[[str, bool], str] | None = field(default=None, repr=False, compare=False)
    """``(prompt, secret) -> answer`` in the terminal, for a flow's ``ask`` (``None``: none)."""
    tell: Callable[[str], Any] | None = field(default=None, repr=False, compare=False)
    """Shown to the person while the window is open (a flow's ``person`` messages)."""
    base_url: str = ""
    """The API's base URL, for a flow's ``{base_url}`` (default: the login URL's origin)."""

    @classmethod
    def from_settings(
        cls, settings: Mapping[str, Any] | None, base_url: str = ""
    ) -> BrowserLogin | None:
        """Read ``cli.auth.<scheme>.browser``; ``None`` when the scheme has none."""
        raw = (settings or {}).get("browser")
        if raw is None:
            return None
        if not isinstance(raw, Mapping):
            raise ConfigError("auth browser settings must be a mapping")
        url = str(raw.get("login_url") or "{base_url}/")
        if "{base_url}" in url:
            if not base_url:
                raise ConfigError("the browser login URL needs the base URL; set --base-url")
            url = url.replace("{base_url}", base_url.rstrip("/"))
        cookies = raw.get("cookies")
        if (
            not isinstance(cookies, list)
            or not cookies
            or not all(isinstance(c, str) for c in cookies)
        ):
            raise ConfigError("auth browser 'cookies' must list the session cookie names")
        headers = raw.get("headers") or {}
        if not isinstance(headers, Mapping):
            raise ConfigError("auth browser 'headers' must map names to values")
        domain = str(raw.get("domain") or urlsplit(url).hostname or "")
        hosts = raw.get("signin_hosts") or []
        if not isinstance(hosts, list) or not all(isinstance(h, str) for h in hosts):
            raise ConfigError("auth browser 'signin_hosts' must list host names or globs")
        attempts = raw.get("sign_in_attempts", SIGN_IN_ATTEMPTS)
        if not _attempts_ok(attempts):
            raise ConfigError(f"auth browser 'sign_in_attempts' must be {ATTEMPTS_RANGE}")
        return cls(
            url,
            tuple(cookies),
            {str(k): str(v) for k, v in headers.items()},
            domain,
            tuple(hosts),
            sign_in_attempts=attempts,
            base_url=base_url.rstrip("/"),
            flow=parse_flow(raw.get("flow"), "auth browser 'flow'"),
            password_entry=parse_password_entry(
                raw.get("password_entry"), "auth browser 'password_entry'"
            ),
        )

    def with_flow(self, extra: Mapping[str, Any], where: str) -> BrowserLogin:
        """Add a local flow file's steps (first) and sign-in hosts (an IdP or portal).

        ``extra`` may hold ``flow``, ``signin_hosts`` and ``password_entry`` (which can
        only make the password the person's, never the other way).
        """
        allowed = {"flow", "signin_hosts", "password_entry"}
        if not isinstance(extra, Mapping) or set(extra) - allowed:
            raise ConfigError(f"{where} allows {', '.join(sorted(allowed))}")
        hosts = extra.get("signin_hosts") or []
        if not isinstance(hosts, list) or not all(isinstance(h, str) for h in hosts):
            raise ConfigError(f"{where}: 'signin_hosts' must list host names or globs")
        entry = parse_password_entry(extra.get("password_entry"), f"{where}: 'password_entry'")
        return replace(
            self,
            flow=parse_flow(extra.get("flow"), f"{where}: 'flow'") + self.flow,
            signin_hosts=tuple(dict.fromkeys((*self.signin_hosts, *hosts))),
            password_entry="person" if "person" in (entry, self.password_entry) else "auto",
        )

    @property
    def person_types_password(self) -> bool:
        """``password_entry: person``: the person always types the password."""
        return self.password_entry == "person"  # noqa: S105 (a mode, not a password)

    def password_page(self, url: str) -> bool:
        """Whether a saved password may be typed into, or sent to, ``url``.

        A trusted page (``trusted_page``) over HTTPS; plain HTTP only on this machine.
        """
        parts = urlsplit(url)
        local = (parts.hostname or "").lower() in LOOPBACK
        return self.trusted_page(url) and (parts.scheme == "https" or local)

    @property
    def password_scope(self) -> list[str]:
        """What a saved password was approved for: the login origin and the sign-in hosts."""
        domain = (self.domain or urlsplit(self.login_url).hostname or "").lower()
        return sorted({_origin(self.login_url), domain, *self.signin_hosts})

    def trusted_page(self, url: str) -> bool:
        """Whether ``url`` is safe to type the username into.

        Only the login URL's host, the cookie domain, and the configured ``signin_hosts``
        (never a guess from the host or path), over HTTPS; plain HTTP only for the login
        URL's own origin when it is HTTP.
        """
        parts = urlsplit(url)
        login = urlsplit(self.login_url)
        host = (parts.hostname or "").lower()
        if not host:
            return False
        if parts.scheme != "https":
            # plain HTTP only for the configured login origin itself (a local app)
            return parts.scheme == login.scheme == "http" and _origin(url) == _origin(
                self.login_url
            )
        if host in {(login.hostname or "").lower(), self.domain.lower()}:
            return True
        return any(fnmatch.fnmatch(host, pattern.lower()) for pattern in self.signin_hosts)

    def sign_in_redirect(self, location: str) -> bool:
        """Whether a redirect to ``location`` sends the person to sign in again."""
        parts = urlsplit(location)
        host = (parts.hostname or "").lower()
        if not host or host == self.domain.lower():
            return False
        if self.signin_hosts:
            return any(fnmatch.fnmatch(host, pattern.lower()) for pattern in self.signin_hosts)
        tokens = {*host.split("."), *(s.lower() for s in parts.path.split("/"))}
        return not tokens.isdisjoint(SIGN_IN_WORDS)


Cookie = dict[str, Any]
"""A captured cookie: ``name``, ``value``, ``domain``, ``path``, ``secure``, ``expires``."""

Capture = Callable[[BrowserLogin, Path, bool, float, str | None], list[Cookie]]
"""``(login, profile_dir, headless, timeout, browser) -> cookies``; replaceable in tests."""


def browser_root(program: str, environ: Mapping[str, str]) -> Path:
    """Return the directory that holds every browser profile of ``program``."""
    if environ.get("XDG_STATE_HOME"):
        root = Path(environ["XDG_STATE_HOME"])
    elif sys.platform == "win32" and environ.get("LOCALAPPDATA"):
        root = Path(environ["LOCALAPPDATA"])
    else:
        root = Path.home() / ".local" / "state"
    return root / _component(program, "program") / "browser"


def profile_dir(program: str, profile: str, environ: Mapping[str, str], scheme: str = "") -> Path:
    """Return the persistent browser directory for ``program``, ``profile`` and ``scheme``."""
    path = browser_root(program, environ) / _component(profile or "default", "profile")
    return path / _component(scheme, "scheme") if scheme else path


def _component(name: str, what: str) -> str:
    """Return ``name`` if it is safe as one path component."""
    if not _SAFE_NAME.fullmatch(name) or name in (".", ".."):
        raise ConfigError(f"invalid {what} name for a browser profile: {name!r}")
    return name


def cookie_header(cookies: list[Cookie], url: str, now: float | None = None) -> str:
    """Return the ``Cookie`` header a browser would send to ``url`` (RFC 6265 matching)."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    path = parts.path or "/"
    moment = time.time() if now is None else now
    chosen: list[tuple[int, str]] = []
    for cookie in cookies:
        domain = str(cookie.get("domain") or "").lower()
        if domain.startswith("."):
            if host != domain[1:] and not host.endswith(domain):
                continue
        elif host != domain:
            continue  # host-only cookie
        cookie_path = str(cookie.get("path") or "/")
        if not (path == cookie_path or path.startswith(cookie_path.rstrip("/") + "/")):
            continue
        if cookie.get("secure") and parts.scheme != "https":
            continue
        expires = cookie.get("expires")
        if isinstance(expires, int | float) and 0 < expires < moment:
            continue
        chosen.append((len(cookie_path), f"{cookie['name']}={cookie['value']}"))
    chosen.sort(key=lambda item: -item[0])  # longer paths first, as browsers send them
    return "; ".join(text for _, text in chosen)


def playwright_capture(
    login: BrowserLogin, directory: Path, headless: bool, timeout: float, browser: str | None
) -> list[Cookie]:
    """Open ``login.login_url`` in a persistent profile and wait for the session cookies."""
    try:
        api: Any = importlib.import_module("playwright.sync_api")  # optional dependency
    except ImportError:
        raise AuthError(
            "browser sign-in needs Playwright: install codapact[browser] (pip install playwright)"
        ) from None
    directory.mkdir(parents=True, exist_ok=True)
    if login.person_types_password:
        login = replace(login, password="")  # never typed for the person
    choices = (browser,) if browser else BROWSERS
    errors: list[str] = []
    playwright_error: type[Exception] = api.Error
    with api.sync_playwright() as playwright:
        for choice in choices:
            options: dict[str, Any] = {"headless": headless}
            # a flow can type the password or a secret answer even without a username
            guarded = bool((login.password and login.username) or login.flow)
            if guarded:
                options["service_workers"] = "block"  # so every request passes the guard
            if choice != "chromium":
                options["channel"] = choice
            try:
                context = playwright.chromium.launch_persistent_context(str(directory), **options)
            except playwright_error as error:
                errors.append(f"{choice}: {str(error).splitlines()[0]}")
                continue
            try:
                steps = Steps(login.trace, window=not headless)
                secrets: list[str] = []  # a flow's secret answers, guarded like the password
                if guarded:
                    guard_password(context, login, secrets)
                page = context.pages[0] if context.pages else context.new_page()
                page.goto(login.login_url)
                deadline = time.monotonic() + timeout
                filled: set[str] = set()  # submitted steps (what sign_in_attempts counts)
                flow = _flow_run(login, page, context, playwright_error, steps, deadline)
                if flow is not None:
                    flow.protect = secrets.append
                    flow.submitted = filled  # one sign_in_attempts budget for both
                prefilled: set[str] = set()  # pages whose username box was only filled
                typing = login  # the password is submitted once; then the page is the person's
                again = 0  # polls a password box has shown without the submitted password
                while time.monotonic() < deadline:
                    steps.page(str(page.url))
                    found = session_cookies(context.cookies(), login)
                    if found and _on_host(page.url, login.domain):
                        steps.note("signed in: got the session cookies")
                        return found
                    href = str(page.url)
                    owner = None
                    if flow is not None:
                        # one password attempt per sign-in, whichever handler typed it
                        flow.typed_password = flow.typed_password or typing is not login
                        owner = flow.poll()
                        if flow.typed_password:
                            typing = replace(login, password="")
                    if owner is not None and owner.startswith("stopped:"):
                        steps.note(owner)
                        return []
                    if owner is not None:  # a declared step owns this page
                        if typing is not login:  # a wrong password asked for again?
                            shown = _asked_again(page, login, playwright_error)
                            again = again + 1 if shown else 0
                            if again == ASKED_AGAIN_POLLS:
                                steps.note(ASKED_AGAIN)
                    elif login.username and login.trusted_page(href):
                        if headless and not login.password:
                            pass  # nothing to type without a window but the saved password
                        elif headless or login.password_page(href):
                            outcome = sign_in_headless(page, typing, filled, playwright_error)
                            if outcome == "manual" and typing is not login:
                                outcome = "again"  # the password was already submitted once
                            steps.outcome(outcome)
                            if outcome == "password":
                                typing = replace(login, password="")
                            if not headless and outcome in ("manual", "again", "stuck"):
                                # fill only: the person types the rest (or the button waits)
                                prefill_username(
                                    page, login.username, prefilled, playwright_error, href
                                )
                            if outcome == "again":  # a new page, its password box empty
                                steps.note(ASKED_AGAIN)
                            elif typing is not login:  # the same page, emptied
                                shown = _asked_again(page, login, playwright_error)
                                again = again + 1 if shown else 0
                                if again == ASKED_AGAIN_POLLS:
                                    steps.note(ASKED_AGAIN)
                        else:  # a plain-HTTP page: the username only, and not submitted
                            prefill_username(page, login.username, prefilled, playwright_error)
                    elif login.password:
                        steps.note("not a trusted sign-in page: nothing typed (see signin_hosts)")
                    page.wait_for_timeout(500)
                steps.note(f"gave up after {int(timeout)} s without the session cookies")
                return []
            except playwright_error as error:  # page closed, navigation failed...
                raise AuthError(f"browser sign-in failed: {str(error).splitlines()[0]}") from None
            finally:
                try:
                    context.close()
                except playwright_error:
                    pass
    raise AuthError("could not start a browser (" + "; ".join(errors) + ")")


def _flow_run(
    login: BrowserLogin,
    page: Any,
    context: Any,
    error: type[Exception],
    steps: Steps,
    deadline: float,
) -> FlowRun | None:
    """The declared steps of ``login`` against ``page`` (``None`` when there are none)."""
    if not login.flow:
        return None
    return FlowRun(
        login.flow,
        login,
        page,
        context,
        error,
        window=steps.window,
        trace=steps.note,
        tell=login.tell if steps.window else None,
        ask=login.ask if steps.window else None,
        session=lambda: (
            bool(session_cookies(context.cookies(), login)) and _on_host(page.url, login.domain)
        ),
        deadline=deadline,
    )


def shown_url(url: str) -> str:
    """``url`` safe to print: no user name or password, query or fragment."""
    parts = urlsplit(url)
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{parts.hostname or ''}{port}{parts.path}"


def _shown_host(url: str) -> str:
    parts = urlsplit(url)
    return (parts.hostname or "") + (f":{parts.port}" if parts.port else "")


ASKED_AGAIN = "the sign-in page asked for the password again (a wrong password?)"
"""Traced when a password box without the submitted password shows after the submission."""
ASKED_AGAIN_POLLS = 2
"""Polls (half a second each) such a box must show for, so a page being replaced is not it."""

ASKED_AGAIN_SCRIPT = """(href) => {
  if (location.href !== href) return false;
  const code = /(^|[-_ ])(otp|totp|mfa|2fa|passcode|verification|code)([-_ ]|$)/i;
  const boxes = Array.from(document.querySelectorAll("input[type=password]")).filter(
    (el) => el.offsetParent !== null && getComputedStyle(el).visibility === "visible" &&
      !el.disabled
  );
  if (boxes.some((el) => /one-time-code|new-password/i.test(el.autocomplete || "") ||
      code.test(el.name) || code.test(el.id))) return false;  // 2FA or a new password
  return boxes.length === 1 && boxes[0].value === "";
}"""
"""Whether the page (still at ``href``) shows one empty sign-in password box: asked again."""


def _asked_again(page: Any, login: BrowserLogin, error: type[Exception]) -> bool:
    """Whether a trusted sign-in page asks for the password again (no secret is passed)."""
    href = str(page.url)
    if not login.password_page(href):
        return False
    try:
        return bool(page.evaluate(ASKED_AGAIN_SCRIPT, href))
    except error:
        return False


OUTCOMES = {
    "username": "typed the username and submitted",
    "password": "typed the password and submitted",
    "manual": "waiting: type the password in the window (none was given)",
    "again": "stopped: the sign-in page asked for the password again (a wrong password?)",
    "typing": "waiting: the password box already has text; it is left as it is",
    "challenge": "stopped: a one-time-code (2FA) page; run auth login to enter the code",
    "unclear": "stopped: a page with several or new-password boxes",
    "other-account": "stopped: the form names another account",
    "unsafe": "stopped: the form would send the password to an untrusted or plain-HTTP page",
    "not-sign-in": "skipped: not a sign-in page",
    "stuck": "stopped: no form, or its submit button is disabled (a CAPTCHA?)",
    "changed": "stopped: the form changed while it was filled",
    "done": "waiting: this page was already submitted (a wrong password stays here)",
    "limit": "stopped: reached sign_in_attempts (the most form submissions per renewal)",
}
"""What each ``sign_in_headless`` outcome means, for a trace."""

WINDOW_OUTCOMES = {
    "challenge": "waiting: a one-time-code (2FA) page: enter the code in the window",
    "done": "waiting: this page was already submitted once: finish it in the window",
    "limit": "waiting: reached sign_in_attempts: finish signing in in the window",
    "again": "waiting: the password was submitted once: type it in the window if it was wrong",
    "unsafe": "warning: this form would send the password to an untrusted or plain-HTTP page, "
    "or in its URL; check the address before typing it",
}
"""The outcomes that read differently while a window is open for the person."""


@dataclass(slots=True)
class Steps:
    """Tell a trace what a sign-in does, once per change (pages without their query)."""

    trace: Callable[[str], Any] | None
    window: bool = False
    """A window is open: stops hand over to the person rather than end the sign-in."""
    last: str = ""
    url: str = ""

    def note(self, text: str) -> None:
        if self.trace is not None and text != self.last:
            self.last = text
            self.trace(text)

    def page(self, url: str) -> None:
        shown = shown_url(url)
        if shown != self.url:
            self.url = shown
            self.note(f"page {shown}")

    def outcome(self, outcome: str) -> None:
        if self.window and outcome in WINDOW_OUTCOMES:
            self.note(WINDOW_OUTCOMES[outcome])
        elif outcome in OUTCOMES:
            text = OUTCOMES[outcome]
            if self.window and text.startswith("stopped:"):
                text = "waiting:" + text.removeprefix("stopped:") + ": finish in the window"
            self.note(text)


def guard_password(context: Any, login: BrowserLogin, extra: list[str] | None = None) -> None:
    """Block every request that would carry the saved password where it may not go.

    The form checks run in the page, which can still change the request on submit; this
    checks the request the browser really sends. One carrying the password (raw, URL- or
    JSON-encoded) must be a ``POST`` to a password page (``BrowserLogin.password_page``)
    and never has it in its URL; a ``307``/``308`` redirect that would resend it elsewhere
    is stopped too. ``extra`` holds more secrets (a flow's secret answers), read on each
    request, so one added later is guarded from then on.
    """
    secrets = extra if extra is not None else []

    def marks() -> list[bytes]:
        found: set[str] = set()
        for secret in (login.password, *secrets):
            found |= {secret, quote_plus(secret), quote(secret, safe=""), json.dumps(secret)[1:-1]}
        return [f.encode() for f in found if f]

    def carries(data: bytes) -> bool:
        return any(mark in data for mark in marks())

    def handle(route: Any) -> None:
        request = route.request
        url = str(request.url)
        blocked = f"blocked a request carrying the password to {_shown_host(url)}"
        if carries(url.encode()) or carries(unquote_plus(url).encode()):
            _tell(login, blocked)
            route.abort()
            return
        if not carries(request.post_data_buffer or b""):
            route.continue_()
            return
        if request.method != "POST" or not login.password_page(url):
            _tell(login, blocked)
            route.abort()
            return
        response = route.fetch(max_redirects=0)
        location = urljoin(url, response.headers.get("location", ""))
        if response.status in (307, 308) and not login.password_page(location):
            _tell(login, f"blocked a redirect resending the password to {_shown_host(location)}")
            route.abort()
            return
        route.fulfill(response=response)

    context.route("**/*", handle)


def _tell(login: BrowserLogin, text: str) -> None:
    if login.trace is not None:
        login.trace(text)


USERNAME_FIELDS = (
    "input[autocomplete~='username']",
    "input[type='email']",
    "input[name='username']",
    "input[name='email']",
    "input[name='loginfmt']",
    "input[id='username']",
)
"""Selectors for the username box of common sign-in pages (Atlassian, Okta, Entra ID…)."""


PREFILL_SCRIPT = """(box, [name, href]) => {
  if (location.href !== href || box.value) return false;
  const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
  set.call(box, name);
  box.dispatchEvent(new Event("input", { bubbles: true }));
  box.dispatchEvent(new Event("change", { bubbles: true }));
  return true;
}"""
"""Fill ``box`` only if its document is still the checked page and the box is still empty."""


def prefill_username(
    page: Any, username: str, filled: set[str], error: type[Exception], checked: str = ""
) -> bool:
    """Type ``username`` into the page's empty, visible username field, once per URL.

    The caller has checked that ``page.url`` is trusted; the fill itself re-checks, in
    the same step, that the field's document is still at that URL and the field is
    still empty, so a navigation or the person's typing in between wins. Best effort: a
    page without such a field is left for the person. Return whether a field was filled.
    ``checked`` is the URL the caller trusted, when the page may have moved since.
    """
    href = checked or str(page.url)
    url = href.split("?", 1)[0]
    if url in filled:
        return False
    try:
        for selector in USERNAME_FIELDS:
            box = page.locator(selector + ":visible").first
            if box.count():
                done = bool(box.evaluate(PREFILL_SCRIPT, [username, href], timeout=2000))
                filled.add(url)
                return done
    except error:
        return False
    return False


SIGN_IN_SCRIPT = """([mode, name, secret, href, selectors, done, expect, signinPage, mark]) => {
  const tag = "data-codapact-fill";
  const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
  const result = (() => {
  if (location.href !== href) return { outcome: "moved" };
  // laid out and not visibility:hidden (a password box kept hidden until the email is in)
  const laidOut = (el) =>
    !!el && el.offsetParent !== null && getComputedStyle(el).visibility === "visible";
  const shown = (el) => laidOut(el) && !el.disabled;
  const visible = (root, s) => Array.from(root.querySelectorAll(s)).filter(shown);
  const otp = /(^|[-_ ])(otp|totp|mfa|2fa|passcode|verification|code)([-_ ]|$)/i;
  const challenge = () => visible(document, "input").some(
    (el) => /one-time-code/i.test(el.autocomplete || "") || otp.test(el.name) || otp.test(el.id)
  );
  if (challenge()) return { outcome: "challenge" };
  const passes = visible(document, "input[type=password]");
  if (passes.length > 1 || passes.some((el) => /new-password/i.test(el.autocomplete || "")))
    return { outcome: "unclear" };
  const pass = passes[0];
  if (pass && !pass.form) return { outcome: "stuck" };
  // the password's own form decides; its controls include those tied by form="…"
  const owned = (form) => Array.from(form.elements);
  const matching = (els, s) => els.filter((el) => el.matches(s));
  const user = pass
    ? selectors.flatMap((s) => matching(owned(pass.form), s)).find(shown)
    : selectors.flatMap((s) => visible(document, s))[0];
  if (!user && !pass) return { outcome: "none" };
  const step = pass ? "password" : "username";
  if (done.includes(step)) return { outcome: "done" };
  // the person's text is never overwritten; in "submit" the box holds what codapact typed
  if (pass && pass.value && !(mode === "submit" && pass.value === secret))
    return { outcome: "typing" };
  const strong = "input[autocomplete~='username'], input[name='username'], " +
    "input[name='loginfmt'], input[id='username']";
  // a password only on a sign-in page; a username alone also where the box says so
  if (!signinPage && (pass || !user.matches(strong))) return { outcome: "not-sign-in" };
  const form = (pass || user).form;
  if (!form) return { outcome: "stuck" };
  const account = /^(user(_?name)?|e-?mail|login(_?(hint|name|id))?|loginfmt|identifier)$/i;
  const accounts = () => selectors.flatMap((s) => matching(owned(form), s)).concat(
    owned(form).filter((el) => el.type === "hidden" && account.test(el.name || ""))
  );
  const wanted = name.trim().toLowerCase();
  const otherAccount = () =>
    accounts().some((el) => el.value && el.value.trim().toLowerCase() !== wanted);
  if (otherAccount()) return { outcome: "other-account" };
  const plan = () => {
    const button =
      matching(owned(form), "button[type=submit], input[type=submit], button:not([type])").find(
        laidOut
      ) || null;
    const own = (attr) => button && button.getAttribute(attr) !== null;
    const dest = (own("formaction") ? button.formAction : form.action) || location.href;
    const method = own("formmethod") ? button.formMethod : form.method;  // effective
    return { outcome: step, dest, method, button, blocked: !!button && button.disabled };
  };
  const same = (a, b) =>
    !!b && a.outcome === b.outcome && a.dest === b.dest && a.method === b.method;
  const before = plan();
  const report = ({ button, ...rest }) => rest;
  if (mode === "inspect") {
    // mark the boxes for the browser's own typing (trusted input, as a password manager)
    document.querySelectorAll(`[${tag}]`).forEach((el) => el.removeAttribute(tag));
    const fill = [];
    if (user && !user.value) { user.setAttribute(tag, `${mark}-user`); fill.push("user"); }
    if (pass) { pass.setAttribute(tag, `${mark}-pass`); fill.push("pass"); }
    return { ...report(before), fill };
  }
  if (!same(before, expect)) return { outcome: "changed" };
  if (pass && pass.getAttribute(tag) !== `${mark}-pass`) return { outcome: "changed" };
  if (mode === "verify")  // still as inspected, and its button usable: type the password
    return { outcome: before.blocked ? "stuck" : "ok" };
  const put = (el, value) => {
    set.call(el, value);
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
  };
  // only what the browser's typing did not already put there
  if (user && !user.value) put(user, name);
  // the browser typed the password: a box the page emptied or changed is not refilled
  if (pass && pass.value !== secret) return { outcome: "changed" };
  const after = plan();  // the fill's events may have changed the form
  if (!same(after, expect) || after.blocked) {
    return { outcome: after.blocked ? "stuck" : "changed" };
  }
  if (pass) {  // a password never goes in a URL, whatever the page asked for
    form.method = "post";
    if (after.button && after.button.getAttribute("formmethod") !== null)
      after.button.formMethod = "post";
  }
  if (after.button) {
    // the browser clicks it (a trusted click, as a person's); id.atlassian.com refuses a
    // password step submitted by page script. The click comes a moment later, so the
    // checks run again as it arrives, before the page's own handlers: anything changed
    // in between (another account, the destination, the password) cancels it
    const button = after.button;
    const ready = plan();
    let settled = false;  // the click (or a submission it set off) arrived and passed
    const intact = (marked) => {
      const now = plan();
      const boxes = visible(document, "input[type=password]");
      // the same step as checked: no 2FA or new-password box since, the same password box
      const step = pass
        ? boxes.length === 1 && boxes[0] === pass && pass.form === form &&
          pass.value === secret && !/new-password/i.test(pass.autocomplete || "")
        : boxes.length === 0;
      return marked === button && location.href === href && !challenge() && step &&
        !otherAccount() && same(now, ready) && !now.blocked && now.button === button;
    };
    const stop = () => {
      window.removeEventListener("click", onClick, true);
      window.removeEventListener("submit", onSubmit, true);
      delete window.__codapactGuard;
    };
    let refused = false;  // once refused, the rest of this press is refused too
    const cancel = (e) => {
      refused = true;
      e.preventDefault();
      e.stopImmediatePropagation();
      window.__codapactCancelled = mark;
      document.querySelectorAll(`[${tag}="${mark}-pass"]`).forEach((box) => {
        if (box.value === secret) put(box, "");
      });
    };
    const onClick = (e) => {
      if (!(e.target instanceof Element)) return;
      // a marked button that is not this one (a page that cloned the form) is refused too
      const marked = e.target.closest(`[${tag}="${mark}-submit"]`);
      if (!marked && !button.contains(e.target)) return;
      if (refused || !intact(marked)) return cancel(e);
      settled = true;
      window.removeEventListener("click", onClick, true);
    };
    // a page can also submit from the press itself (mousedown comes before click)
    const onSubmit = (e) => {
      const target = e.target;
      if (!(target instanceof HTMLFormElement)) return;
      const copy = target !== form && target.querySelector(`[${tag}="${mark}-submit"]`);
      if (target !== form && !copy) return;
      if (refused || !intact(copy ? copy : button)) return cancel(e);
      settled = true;
      stop();
    };
    window.addEventListener("click", onClick, true);
    window.addEventListener("submit", onSubmit, true);
    window.__codapactGuard = { mark, stop, pending: () => !settled };
    button.setAttribute(tag, `${mark}-submit`);
    return { ...report(after), click: true };
  }
  form.requestSubmit();
  return report(after);
  })();
  if (mode === "submit" || (mode === "verify" && result.outcome !== "ok")) {
    // nothing submitted: take back the password codapact typed into the marked box
    const box = document.querySelector(`[${tag}="${mark}-pass"]`);
    const unsent = !["username", "password"].includes(result.outcome);
    if (mode === "submit" && box && box.value === secret && unsent) {
      set.call(box, "");  // and tell the page, so state copied from the box goes too
      box.dispatchEvent(new Event("input", { bubbles: true }));
      box.dispatchEvent(new Event("change", { bubbles: true }));
    }
    // the button the browser clicks, and the password to empty if that click fails
    const keep = result.click ? [`${mark}-submit`, `${mark}-pass`] : [];
    document.querySelectorAll(`[${tag}]`).forEach((el) => {
      if (!keep.includes(el.getAttribute(tag))) el.removeAttribute(tag);
    });
  }
  return result;
}"""
"""Inspect the checked page's sign-in form, or fill and submit it as inspected.

The password's own form is the one checked and submitted. Pages with a one-time-code
box, several password boxes or a new-password box, a form naming another account (even in
a hidden field), a disabled submit button, an email-only form off a sign-in page, or no
form at all are left alone. After filling, the form is checked again before it submits,
and a password is always posted."""


def _sign_in_page(login: BrowserLogin, url: str) -> bool:
    """Whether ``url`` is a sign-in page (a ``signin_hosts`` host, or sign-in words)."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if any(fnmatch.fnmatch(host, pattern.lower()) for pattern in login.signin_hosts):
        return True
    tokens = {*host.split("."), *(s.lower() for s in parts.path.split("/"))}
    return not tokens.isdisjoint(SIGN_IN_WORDS)


FILL_TAG = "data-codapact-fill"
"""The attribute ``SIGN_IN_SCRIPT`` marks the boxes with for the browser's own typing."""


def _type_box(
    page: Any, mark: str, kind: str, value: str, typing: Callable[[], None] | None = None
) -> bool:
    """Type ``value`` into a marked box with the browser's input (trusted, like autofill).

    Some sign-in pages (id.atlassian.com) refuse a password set by page script; the
    browser's own text input is what a person's typing or a password manager produces.
    The marks carry a random ``mark`` set on the inspected document, so a page that
    replaced it has no box to type into. A box that already has text is left as it is
    (False). ``typing`` runs just before the text goes in. Leaving the box commits it
    (its ``change`` event).
    """
    box = page.locator(f'[{FILL_TAG}="{mark}-{kind}"]')
    if box.input_value(timeout=2000):
        return False
    if typing:
        typing()
    box.fill(value, timeout=2000)
    box.blur(timeout=2000)
    return True


def _clear_password(page: Any, login: BrowserLogin, mark: str, error: type[Exception]) -> None:
    """Empty the marked password box if it still holds the typed password (best effort)."""
    try:
        box = page.locator(f'[{FILL_TAG}="{mark}-pass"]')
        if box.input_value(timeout=1000) == login.password:
            box.fill("", timeout=1000)
            box.blur(timeout=1000)  # its change event: a copy the page kept goes too
    except error:
        pass  # the page moved on: the box is gone with it


UNMARK_SCRIPT = f"""([mark, secret, failed]) => {{
  const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
  const guard = window.__codapactGuard;
  const pending = !!guard && guard.mark === mark && guard.pending();
  if (guard && guard.mark === mark) guard.stop();
  const cancelled = window.__codapactCancelled === mark;
  delete window.__codapactCancelled;
  const unsent = failed || pending || cancelled;
  document.querySelectorAll('[{FILL_TAG}]').forEach((el) => {{
    if (!(el.getAttribute('{FILL_TAG}') || '').startsWith(mark + '-')) return;
    // every marked copy of the password box, and the page told, when nothing went out
    if (unsent && el.value === secret && el.getAttribute('{FILL_TAG}') === mark + '-pass') {{
      set.call(el, '');
      el.dispatchEvent(new Event('input', {{ bubbles: true }}));
      el.dispatchEvent(new Event('change', {{ bubbles: true }}));
    }}
    el.removeAttribute('{FILL_TAG}');
  }});
  return unsent;
}}"""
"""Take a step's marks and click check off, if the page is still there. Return whether
nothing went out: ``failed`` (the click failed), a click that never arrived (the check
still waiting) or one the check cancelled; then the typed password is emptied too."""


def _click_submit(page: Any, mark: str, secret: str, error: type[Exception]) -> bool:
    """Click the marked submit button with the browser's own input (a trusted click).

    ``SIGN_IN_SCRIPT`` has checked the form and marked its button just before. A page
    script's ``click()`` is an untrusted event, and some sign-in pages (id.atlassian.com)
    refuse a password step submitted that way, as they refuse a password set by script.
    Return whether nothing went out (the check cancelled the click, or it never arrived).
    """
    page.locator(f'[{FILL_TAG}="{mark}-submit"]').click(timeout=5000)
    return _unmark(page, mark, secret, error)


def _unmark(
    page: Any, mark: str, secret: str, error: type[Exception], failed: bool = False
) -> bool:
    """Remove ``mark``'s marks and click check (best effort, no waiting); see UNMARK_SCRIPT.

    Return whether nothing went out (the typed password then emptied).
    """
    try:
        return page.evaluate(UNMARK_SCRIPT, [mark, secret, failed]) is True
    except error:
        return False  # mid-navigation: the click went, and the old document goes with it


POST_ONLY_SCRIPT = """(href) => {
  if (location.href !== href) return false;
  const boxes = Array.from(document.querySelectorAll("input[type=password]")).filter(
    (el) => el.offsetParent !== null && getComputedStyle(el).visibility === "visible"
  );
  const form = boxes.length === 1 ? boxes[0].form : null;
  if (!form) return false;
  form.method = "post";
  for (const el of form.elements)
    if (el.getAttribute("formmethod") !== null) el.formMethod = "post";
  return form.method === "post";
}"""


def _post_only(page: Any, href: str) -> bool:
    """Make the password's form submit with POST, so the person's password stays out of URLs.

    Pages that sign in through script (id.atlassian.com) leave the form's method at the
    default GET and never submit it natively; forcing POST changes nothing for them and
    keeps a native submit from putting the password in the address.
    """
    try:
        return page.evaluate(POST_ONLY_SCRIPT, href) is True
    except Exception:  # noqa: BLE001 (mid-navigation: the warning stays)
        return False


def sign_in_headless(
    page: Any, login: BrowserLogin, filled: set[str], error: type[Exception]
) -> str:
    """Type the saved username and password into a trusted sign-in page and submit it.

    The caller has checked ``page.url``. The form is inspected first and must submit to a
    trusted page (``BrowserLogin.trusted_page``); the submit step re-checks, in the same
    step of the document and again after filling, that the page and form are still the
    inspected ones (see ``SIGN_IN_SCRIPT``). Each step of a page (the username, then a
    password box that appears on the same URL) is submitted at most once, and a renewal
    stops after ``login.sign_in_attempts`` submissions (MFA, a CAPTCHA or a wrong password
    are left for an interactive ``auth login``). Return what was submitted, or why
    nothing was. Once the password is typed the step counts as submitted ("password"),
    even if the form is then refused, so a rejected password is never typed again.
    """
    href = str(page.url)
    if len(filled) >= login.sign_in_attempts:
        return "limit"
    if not login.password_page(href):
        return "unsafe"
    done = [step for step in ("username", "password") if f"{step} {href}" in filled]
    base = [login.username, login.password, href, list(USERNAME_FIELDS), done]
    flag = _sign_in_page(login, href)
    mark = secrets.token_hex(8)  # binds the boxes to the inspected document
    delivered = False
    try:
        plan = page.evaluate(SIGN_IN_SCRIPT, ["inspect", *base, None, flag, mark])
        outcome = str(plan.get("outcome")) if isinstance(plan, dict) else "none"
        if outcome not in ("username", "password"):
            return outcome
        if not login.password_page(str(plan.get("dest"))):
            return "unsafe"
        if outcome == "password" and not login.password:
            if str(plan.get("method") or "").lower() != "post" and not _post_only(page, href):
                return "unsafe"  # the person's password would go in the URL
            return "manual"  # a window, and the person types it
        if plan.get("blocked"):
            return "stuck"  # a button waiting for validation or a CAPTCHA
        fill = [str(tag) for tag in plan.pop("fill", None) or []]
        if "user" in fill and login.username:
            # a username typed meanwhile is kept; the checks below see its account
            _type_box(page, mark, "user", login.username)
            if "pass" in fill:  # the username's events may have changed the form
                check = page.evaluate(SIGN_IN_SCRIPT, ["verify", *base, plan, flag, mark])
                if not isinstance(check, dict) or check.get("outcome") != "ok":
                    return str(check.get("outcome")) if isinstance(check, dict) else "none"
        if "pass" in fill:

            def typing() -> None:  # the page has the password from here on: counted first
                nonlocal delivered
                delivered = True
                filled.add(f"password {href}")

            if not _type_box(page, mark, "pass", login.password, typing):
                return "typing"  # the person's, never overwritten
        sent = page.evaluate(SIGN_IN_SCRIPT, ["submit", *base, plan, flag, mark])
        if isinstance(sent, dict) and sent.pop("click", False):
            if _click_submit(page, mark, login.password, error):
                sent = {"outcome": "changed"}  # not submitted after all
    except error:
        if delivered:
            _clear_password(page, login, mark, error)
        # every marked copy emptied too, and no check left behind for a click that never came
        _unmark(page, mark, login.password, error, failed=True)
        if delivered:
            return "password"  # it may have gone out (a change handler can submit)
        return "error"
    outcome = str(sent.get("outcome")) if isinstance(sent, dict) else "none"
    if outcome in ("username", "password"):
        filled.add(f"{outcome} {href}")
    elif delivered:
        return "password"  # refused and taken back, but the page saw it: not retried
    return outcome


def session_cookies(cookies: list[Any], login: BrowserLogin) -> list[Cookie]:
    """Return the cookies the login host would receive, once every required name is there."""
    url = f"https://{login.domain}/"
    kept: list[Cookie] = []
    for cookie in cookies:
        item = {
            "name": str(cookie["name"]),
            "value": str(cookie["value"]),
            "domain": str(cookie.get("domain") or ""),
            "path": str(cookie.get("path") or "/"),
            "secure": bool(cookie.get("secure")),
            "expires": cookie.get("expires", -1),
        }
        # a cookie is relevant if the API host would receive it on some path
        if cookie_header([{**item, "path": "/", "secure": False}], url):
            kept.append(item)
    names = {c["name"] for c in kept if c["value"]}
    return kept if all(name in names for name in login.cookies) else []


def _on_host(url: str, domain: str) -> bool:
    return (urlsplit(url).hostname or "").lower() == domain.lower()


def _flow_file(path: str) -> Mapping[str, Any]:
    """Read a local sign-in flow file (``<PREFIX>_SIGNIN_FLOW``): YAML or JSON."""
    try:
        content = Path(path).expanduser().read_bytes()
    except OSError as error:
        raise ConfigError(f"cannot read the sign-in flow file {path}: {error.strerror}") from None
    try:  # the same data-only YAML 1.2 rules as codapact.yaml: `yes` stays a string
        return parse_data(content, f"the sign-in flow file {path}")
    except ContractError as error:
        raise ConfigError(str(error)) from None


def _origin(url: str) -> str:
    """Return ``scheme://host[:port]``, leaving out the scheme's default port."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    port = parts.port if parts.port not in (None, DEFAULT_PORTS.get(scheme)) else None
    return f"{scheme}://{(parts.hostname or '').lower()}" + (f":{port}" if port else "")


def _api_origin(login: BrowserLogin) -> str:
    """The origin requests go to: the host sign-in finishes on, not the login page's host."""
    parts = urlsplit(login.login_url)
    host = login.domain.lower()
    if (parts.hostname or "").lower() == host:
        return _origin(login.login_url)
    return _origin(f"{parts.scheme}://{host}")


def _ephemeral(store: Any) -> bool:
    """Whether ``store`` forgets everything at exit (so the browser must too)."""
    from codapact.runtime.oauth import MemoryTokenStore

    while hasattr(store, "inner"):
        store = store.inner
    return type(store) is MemoryTokenStore


_RENEWING = threading.Lock()
"""One renewal at a time: a browser profile cannot be open twice."""


@dataclass(slots=True)
class BrowserSession:
    """Authenticator that sends saved browser cookies and renews them headlessly."""

    login: BrowserLogin
    store: Any
    key: str
    directory: Path
    login_hint: str
    capture: Capture = field(default_factory=lambda: playwright_capture)  # an instance attribute
    browser: str | None = None
    ephemeral: bool = False
    """Use a throwaway browser profile (the credential store keeps nothing either)."""
    _sent: dict[str, Any] | None = field(default=None, repr=False)
    """The saved record the last request was sent with."""

    def saved(self) -> dict[str, Any]:
        """Return the saved session record (empty when there is none)."""
        data = self.store.load(self.key) or {}
        return (
            data if data.get("type") == "browser" and isinstance(data.get("cookies"), list) else {}
        )

    def cookies(self) -> list[Cookie]:
        """Return the saved cookies (empty when there is no session)."""
        return [c for c in self.saved().get("cookies", []) if isinstance(c, dict)]

    def authenticate(self, request: HttpRequest, scheme: AuthScheme) -> HttpRequest:
        """Add the cookies a browser would send to the request URL, and the configured headers."""
        record = self.saved()
        if not record:
            raise AuthError(f"no {scheme.name} session: run {self.login_hint}")
        origin = str(record.get("origin") or "")
        if origin and origin != _origin(request.url):
            raise AuthError(
                f"the saved {scheme.name} session belongs to {origin}, not {_origin(request.url)}: "
                f"run {self.login_hint}"
            )
        saved = [c for c in record["cookies"] if isinstance(c, dict)]  # the record checked above
        if self._sent is not None and record.get(LOGIN) != self._sent.get(LOGIN):
            self._sent = None  # a retry must not go out as someone else; a new call may
            raise AuthError(f"the {scheme.name} login changed during the request; run it again")
        self._sent = record
        jar = cookie_header(saved, request.url)
        existing = request.headers.get("Cookie") or request.headers.get("cookie") or ""
        headers = dict(self.login.headers)
        if jar or existing:
            headers["Cookie"] = f"{existing}; {jar}" if existing and jar else existing or jar
        return with_headers(request, headers)

    def expired(self, response: HttpResponse, scheme: AuthScheme) -> bool:
        """A redirect to a sign-in page (not just any other host) means the session ended."""
        del scheme
        if response.status not in REDIRECTS:
            return False
        return self.login.sign_in_redirect(response.header("Location") or "")

    def refresh(self, scheme: AuthScheme) -> bool:
        """Sign in again without a window; return whether a new session was saved.

        With a saved password, the renewal also types it into trusted sign-in pages.
        Calls whose session ended together renew it once: the others find new cookies.
        After a logout or another login, the request is not sent again: it could then run
        under another account.
        """
        del scheme
        with _RENEWING:
            if self._sent is not None:
                record = self.saved()
                if not record or record.get(LOGIN) != self._sent.get(LOGIN):
                    return False
                if record["cookies"] != self._sent["cookies"]:
                    return True
            return self.renew() == "renewed"

    def renew(self) -> str:
        """Sign in again without a window and say how it went.

        ``renewed`` (new cookies saved), ``unchanged`` (the browser only had the saved
        session), ``failed: …``, or ``unavailable`` (no browser profile or password).
        """
        password = self.password()
        if self.ephemeral or not (self.directory.exists() or password):
            return "unavailable"
        before = self.saved()
        seen: list[str] = []
        outer = self.login.trace

        def trace(text: str) -> None:
            seen.append(text)
            if outer is not None:
                outer(text)

        login = replace(self.login, password=password, trace=trace)
        try:
            cookies = self.capture(login, self.directory, True, RENEW_TIMEOUT, self.browser)
        except AuthError as error:
            if _password_went(seen):
                self._pause_password(str(error))  # it went out; the browser then failed
            return f"failed: {error}"
        if not cookies:
            stops = [t for t in seen if t.startswith(("stopped:", "waiting:", "blocked "))]
            reason = stops[-1] if stops else (seen[-1] if seen else "no session cookies")
            if _password_went(seen):
                # A wrong password or a 2FA page: do not retry it on every command (a
                # lockout or CAPTCHA); the next auth login saves a new one.
                self._pause_password(reason)
            return f"failed: {reason}"
        if cookies == self.cookies():
            return "unchanged"
        now = self.saved()
        if bool(now) != bool(before) or now.get(LOGIN) != before.get(LOGIN):
            return "failed: the login was replaced or removed meanwhile"
        self.save(cookies, login_id=before.get(LOGIN))
        return "renewed"

    def _pause_password(self, reason: str) -> None:
        record = dict(self.saved())
        if record.get(RENEWAL_PASSWORD):
            record[RENEWAL_PAUSED] = reason
            self.store.save(self.key, record)

    def paused(self) -> str:
        """Why this account's saved password is no longer typed ("" when it still is)."""
        record = self.saved()
        reason = record.get(RENEWAL_PAUSED)
        return str(reason) if reason and self._owns(record) else ""

    def _owns(self, record: Mapping[str, Any]) -> bool:
        """Whether ``record``'s saved password is for this username and these sign-in pages."""
        return (
            isinstance(record.get(RENEWAL_PASSWORD), str)
            and bool(self.login.username)
            and record.get(RENEWAL_USERNAME) == self.login.username
            and record.get(RENEWAL_SCOPE) == self.login.password_scope
        )

    def password(self) -> str:
        """The password saved for headless renewal ("" when none is).

        Only for the username it was saved with: the username lives in the profile
        settings, which another login (another store, say) may have changed since.
        """
        record = self.saved()
        if self.login.person_types_password:
            if RENEWAL_PASSWORD in record:
                self.save_password(None)  # person mode forgets it, whatever renewal does next
            return ""  # password_entry: person: a saved one is never typed (nor trusted)
        if not self._owns(record):
            return ""  # another username, or the sign-in pages changed since it was approved
        if record.get(RENEWAL_PAUSED):
            return ""  # it failed once; wait for the next auth login
        return str(record[RENEWAL_PASSWORD])

    def save_password(self, secret: str | None) -> None:
        """Keep ``secret`` for headless renewal, or forget a saved one (``None``).

        It lives in the session record, so it shares its site and is never a key another
        scheme could own; with no session saved there is nothing to keep it with.
        """
        record = dict(self.saved())
        if not record or (secret is None and RENEWAL_PASSWORD not in record):
            return
        for field_name in RENEWAL_FIELDS:
            record.pop(field_name, None)
        if secret is not None and self.login.username and not self.login.person_types_password:
            record.update(self._renewal(secret))
        self.store.save(self.key, record)

    def _renewal(self, secret: str) -> dict[str, Any]:
        """The record fields of a saved password: it, its username and its scope."""
        return {
            RENEWAL_PASSWORD: secret,
            RENEWAL_USERNAME: self.login.username,
            RENEWAL_SCOPE: self.login.password_scope,
        }

    def sign_in(
        self,
        password: str = "",
        trace: Callable[[str], Any] | None = None,
        *,
        ask: Callable[[str, bool], str] | None = None,
        tell: Callable[[str], Any] | None = None,
    ) -> list[Cookie]:
        """Open a browser window for the person to sign in; save and return the cookies.

        The window types the username and submits it, and ``password`` too when given
        (the same checks as renewal); the person does the rest, such as a 2FA code.
        ``trace`` is told each step; a flow's ``ask`` questions go to ``ask`` and its
        messages for the person to ``tell``.
        """
        login = replace(
            self.login,
            password=password,
            trace=trace or self.login.trace,
            ask=ask or self.login.ask,
            tell=tell or self.login.tell,
        )
        if self.ephemeral:
            with tempfile.TemporaryDirectory(prefix="codapact-browser-") as scratch:
                cookies = self.capture(
                    login, Path(scratch), False, INTERACTIVE_TIMEOUT, self.browser
                )
        else:
            cookies = self.capture(login, self.directory, False, INTERACTIVE_TIMEOUT, self.browser)
        if not cookies:
            raise AuthError(
                f"sign-in did not finish within {int(INTERACTIVE_TIMEOUT)} seconds "
                f"(waiting for {', '.join(self.login.cookies)} on {self.login.domain})"
            )
        self.save(cookies, login_id=secrets.token_hex(8))
        return cookies

    def save(self, cookies: list[Cookie], *, login_id: str | None = None) -> None:
        """Store the session cookies with the origin they were issued for.

        A password saved for renewal (for this site) is kept.
        """
        record: dict[str, Any] = {
            "type": "browser",
            "origin": _api_origin(self.login),
            "cookies": [dict(c) for c in cookies],
            "saved_at": int(time.time()),
        }
        if login_id:
            record[LOGIN] = login_id
        previous = self.saved()
        # paused or not, only auth login replaces or forgets it; in person mode it goes
        if self._owns(previous) and not self.login.person_types_password:
            record.update({k: v for k, v in previous.items() if k in RENEWAL_FIELDS})
        self.store.save(self.key, record)

    @override
    def __repr__(self) -> str:
        """Never render cookies."""
        return f"BrowserSession({self.login.domain})"


def _password_went(seen: list[str]) -> bool:
    """Whether a traced sign-in typed the saved password (into a form or a flow step)."""
    return OUTCOMES["password"] in seen or FLOW_TYPED_NOTE in seen


def forget_profile(directory: Path, root: Path) -> bool:
    """Delete a browser profile directory under ``root``; return whether one existed."""
    target = directory.resolve()
    if root.resolve() not in target.parents:
        raise AuthError(f"refusing to delete {directory}: it is not under {root}")
    if not target.exists():
        return False
    try:
        shutil.rmtree(target)
    except OSError as error:
        raise AuthError(
            f"could not remove the browser profile at {target} ({error.strerror or error}); "
            "close the browser and delete it by hand"
        ) from None
    return True


@dataclass(slots=True)
class BrowserAuth:
    """Credential source for schemes with ``browser`` settings (part of the CLI chain)."""

    configured: Mapping[str, Mapping[str, Any]]
    store: Any
    program: str
    prefix: str
    environ: Mapping[str, str]
    base_url: str = ""
    profile: str = ""
    capture: Capture = field(default_factory=lambda: playwright_capture)  # an instance attribute
    usernames: Mapping[str, str] = field(default_factory=dict)
    """Per scheme, the username pre-filled on the sign-in page (the profile's settings)."""

    def uses_browser(self, scheme: AuthScheme) -> bool:
        """Whether ``scheme`` has ``browser`` settings."""
        return (self.configured.get(scheme.name) or {}).get("browser") is not None

    def directory(self, scheme: AuthScheme, profile: str | None = None) -> Path:
        """Return the browser profile directory of ``scheme`` (one per scheme and profile)."""
        return profile_dir(
            self.program, self.profile if profile is None else profile, self.environ, scheme.name
        )

    def session(
        self,
        scheme: AuthScheme,
        *,
        store: Any = None,
        profile: str | None = None,
        username: str | None = None,
    ) -> BrowserSession | None:
        """Return the session handler for ``scheme`` (with or without saved cookies).

        ``store``, ``profile`` and ``username`` override the chain's (``auth login --new``
        picks a new profile after the chain was built).
        """
        login = BrowserLogin.from_settings(self.configured.get(scheme.name), self.base_url)
        if login is None:
            return None
        flow_file = self.environ.get(f"{self.prefix}_SIGNIN_FLOW")
        if flow_file:
            login = login.with_flow(_flow_file(flow_file), flow_file)
        chosen_user = self.usernames.get(scheme.name, "") if username is None else username
        if chosen_user:
            login = replace(login, username=chosen_user)
        browser = self.environ.get(f"{self.prefix}_BROWSER") or None
        if browser is not None and browser not in BROWSERS:
            raise ConfigError(f"{self.prefix}_BROWSER must be one of {', '.join(BROWSERS)}")
        chosen = self.store if store is None else store
        return BrowserSession(
            login,
            chosen,
            scheme.name,
            self.directory(scheme, profile),
            f"{self.program} auth login --scheme {scheme.name}",
            self.capture,
            browser,
            _ephemeral(chosen),
        )

    def forget(self, scheme: AuthScheme, profile: str | None = None) -> bool:
        """Delete the browser profile of ``scheme``; needs no working login settings.

        A memory credential store signs in with a throwaway profile, so there is nothing
        to delete, and the persistent profile may belong to a file or keyring login.
        """
        if not self.uses_browser(scheme) or _ephemeral(self.store):
            return False
        return forget_profile(
            self.directory(scheme, profile), browser_root(self.program, self.environ)
        )

    def hint(self, scheme: AuthScheme) -> str:
        """Point at the sign-in command (``auth login`` asks for declared fields instead)."""
        if not self.uses_browser(scheme) or (self.configured.get(scheme.name) or {}).get("fields"):
            return ""
        return f"run {self.program} auth login --scheme {scheme.name} to sign in with a browser"

    def credential(self, scheme: AuthScheme) -> BrowserSession | None:
        """Return the session when cookies are saved."""
        try:
            session = self.session(scheme)
        except ConfigError:
            return None
        return session if session is not None and session.cookies() else None


__all__ = [
    "BrowserAuth",
    "BrowserLogin",
    "BrowserSession",
    "browser_root",
    "cookie_header",
    "forget_profile",
    "playwright_capture",
    "profile_dir",
    "session_cookies",
]
