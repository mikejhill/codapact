"""Declared sign-in steps for browser schemes: SSO hops, portals, prompts, waits, hand-offs.

The built-in sign-in recognises common forms by themselves. Sign-ins it cannot read (an
identity provider reached only after the email, an internal portal that must be passed
first, a question only the person can answer, a page that verifies the browser for a few
seconds, a push, passkey or 2FA approval) are declared as steps under
``cli.auth.<scheme>.browser.flow``::

    browser:
      signin_hosts: [portal.corp.example, login.microsoftonline.com, sso.corp.example]
      password_entry: person        # codapact never types the password (default: auto)
      flow:
        - page: "portal.corp.example/*"         # host and path glob, on a trusted page
          do:
            - click: "text=Continue to Jira"
        - page: "login.microsoftonline.com/*"
          when: "input[name=loginfmt]"        # only while this is visible
          do:
            - fill: {into: "input[name=loginfmt]", value: "{username}"}
            - click: "#idSIButton9"           # the page may now move to another host
        - page: "login.microsoftonline.com/*"
          when: "#idRichContext_DisplaySign"
          do:
            - person: {say: "Approve the sign-in on your phone",
                       until: {gone: "#idRichContext_DisplaySign"}}
              timeout: 120

Each step runs on pages whose URL (host and path) matches ``page`` and that are trusted
sign-in pages (the login host, the cookie domain or ``signin_hosts``): list every portal
and identity-provider host there. A step runs once per page URL (``repeat`` raises
that), and ends quietly when the page leaves ``page`` (an SSO redirect after the email),
so the next step picks the new page up. Pages no step owns get the built-in handling.

Actions (one key each, plus ``optional: true`` and ``timeout: <seconds>``):

====================  ======================================================================
``goto: URL``         open a trusted URL (``{base_url}``, ``{login_url}``)
``click: SEL``        click an element
``fill``              ``{into: SEL, value: TEXT}``; ``{username}`` and ``{password}`` fill
                      the saved values (the password only alone, into a password box on an
                      HTTPS trusted page whose form posts to one)
``select``            ``{into: SEL, value: TEXT}``: choose an option
``press``             ``{key: KEY, into: SEL}``: press a key (in an element)
``wait_for``          ``{selector|gone|url: ...}``: until it appears, disappears, or the URL
                      (host and path glob) matches
``wait: SECONDS``     let the page's own checks finish (at most 60), such as a "verifying
                      your browser" countdown
``ask``               ``{prompt: TEXT, into: SEL, secret: BOOL}``: ask the person in the
                      terminal and fill the answer (asked once per sign-in)
``person``            ``{say: TEXT, until: {selector|gone|url|cookie: ...}}``: hand the page
                      to the person (2FA, push, passkey) until the condition holds
====================  ======================================================================

``ask`` and ``person`` need the person: a sign-in without a window (renewal) stops there
and asks for ``auth login``. More actions can be added with ``register_action``.
"""

from __future__ import annotations

import fnmatch
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit

from codapact.core.errors import ConfigError

FLOW_TYPED_NOTE = "flow: typed the password"
"""Traced when a flow step typed the saved password (renewal pauses it if the sign-in fails)."""

PASSWORD_ENTRY = ("auto", "person")
"""``auto``: a saved password may be typed; ``person``: the person always types it."""

DEFAULT_TIMEOUT = 10.0
PERSON_TIMEOUT = 300.0
"""The default for ``ask`` and ``person``: the person needs more than ten seconds."""
MAX_TIMEOUT = 600.0
MAX_WAIT = 60.0
MAX_REPEAT = 5
POLL = 0.25


class FlowFailed(Exception):
    """An action could not run (shown in the trace; the reason never holds a secret)."""


class NeedsPerson(Exception):
    """An action needs the person, and there is no window or terminal."""


class Moved(Exception):
    """The page left the step (or the session arrived) while an action waited."""


@dataclass(frozen=True, slots=True)
class Action:
    """One parsed action: its kind, arguments, and modifiers."""

    kind: str
    args: Mapping[str, Any]
    optional: bool = False
    timeout: float = DEFAULT_TIMEOUT


@dataclass(frozen=True, slots=True)
class Step:
    """Actions for the pages that match ``page`` (and show ``when``)."""

    page: str
    actions: tuple[Action, ...]
    name: str = ""
    when: str = ""
    repeat: int = 1

    def label(self, index: int) -> str:
        """The name traces use (``step <n>`` without one)."""
        return self.name or f"step {index + 1}"


@dataclass(frozen=True, slots=True)
class ActionSpec:
    """How to read an action's settings and run it."""

    parse: Callable[[object, str], Mapping[str, Any]]
    run: Callable[[FlowRun, Mapping[str, Any], float], None]
    describe: Callable[[Mapping[str, Any]], str]
    person: bool = False
    """Needs the person (a window or a terminal); a renewal stops at it."""
    submits: bool = False
    """Can submit a form (a click, a key): a step with one counts toward ``sign_in_attempts``."""


def _text(value: object, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where} must be a non-empty string")
    return value


def _mapping(value: object, where: str, allowed: set[str], required: set[str]) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ConfigError(f"{where} must be a mapping")
    keys = {str(k) for k in value}
    if keys - allowed:
        raise ConfigError(f"{where} allows {', '.join(sorted(allowed))}")
    if required - keys:
        raise ConfigError(f"{where} needs {', '.join(sorted(required - keys))}")
    return {str(k): v for k, v in value.items()}


def _selector(value: object, where: str) -> dict[str, Any]:
    return {"into": _text(value, where)}


def _fill_args(value: object, where: str) -> dict[str, Any]:
    raw = _mapping(value, where, {"into", "value"}, {"into", "value"})
    into = _text(raw["into"], f"{where}.into")
    text = raw["value"]
    if not isinstance(text, str):
        raise ConfigError(f"{where}.value must be a string")
    if "{password}" in text and text != "{password}":
        raise ConfigError(f"{where}.value: '{{password}}' must be the whole value")
    return {"into": into, "value": text}


def _press_args(value: object, where: str) -> dict[str, Any]:
    raw = _mapping(value, where, {"key", "into"}, {"key"})
    args = {"key": _text(raw["key"], f"{where}.key")}
    if "into" in raw:
        args["into"] = _text(raw["into"], f"{where}.into")
    return args


CONDITIONS = ("selector", "gone", "url", "cookie")


def _condition(value: object, where: str, allowed: Sequence[str] = CONDITIONS) -> dict[str, Any]:
    raw = _mapping(value, where, set(allowed), set())
    if len(raw) != 1:
        raise ConfigError(f"{where} needs exactly one of {', '.join(allowed)}")
    ((kind, target),) = raw.items()
    if kind == "cookie":
        names = [target] if isinstance(target, str) else target
        if not isinstance(names, list) or not all(isinstance(n, str) and n for n in names):
            raise ConfigError(f"{where}.cookie must name a cookie or list cookie names")
        return {"cookie": list(names)}
    return {kind: _text(target, f"{where}.{kind}")}


def _wait_for_args(value: object, where: str) -> dict[str, Any]:
    return _condition(value, where, ("selector", "gone", "url"))


def _wait_args(value: object, where: str) -> dict[str, Any]:
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0 < value <= MAX_WAIT:
        raise ConfigError(f"{where} must be a number of seconds from 0 to {int(MAX_WAIT)}")
    return {"seconds": float(value)}


def _goto_args(value: object, where: str) -> dict[str, Any]:
    url = _text(value, where)
    if not url.startswith(("https://", "http://", "{base_url}", "{login_url}", "/")):
        raise ConfigError(f"{where} must be a URL, a path, or start with {{base_url}}")
    return {"url": url}


def _ask_args(value: object, where: str) -> dict[str, Any]:
    raw = _mapping(value, where, {"prompt", "into", "secret"}, {"prompt", "into"})
    secret = raw.get("secret", False)
    if not isinstance(secret, bool):
        raise ConfigError(f"{where}.secret must be true or false")
    return {
        "prompt": _text(raw["prompt"], f"{where}.prompt"),
        "into": _text(raw["into"], f"{where}.into"),
        "secret": secret,
    }


def _person_args(value: object, where: str) -> dict[str, Any]:
    raw = _mapping(value, where, {"say", "until"}, {"say"})
    args: dict[str, Any] = {"say": _text(raw["say"], f"{where}.say")}
    args["until"] = _condition(raw["until"], f"{where}.until") if "until" in raw else {}
    return args


def _condition_text(cond: Mapping[str, Any]) -> str:
    if not cond:
        return "the session"
    ((kind, target),) = cond.items()
    if kind == "cookie":
        return "cookie " + ", ".join(target)
    return {"selector": "", "gone": "no ", "url": "page "}[kind] + str(target)


ACTIONS: dict[str, ActionSpec] = {}
"""The action kinds a step may use (``register_action`` adds more)."""


def register_action(
    name: str,
    parse: Callable[[object, str], Mapping[str, Any]],
    run: Callable[[FlowRun, Mapping[str, Any], float], None],
    describe: Callable[[Mapping[str, Any]], str] | None = None,
    *,
    person: bool = False,
    submits: bool = False,
) -> None:
    """Add an action kind (for example from an auth plugin): parse its settings, run it.

    ``parse(value, where)`` returns its arguments or raises ``ConfigError``;
    ``run(flow, args, timeout)`` acts on ``flow.page`` and raises ``FlowFailed`` when it
    cannot. Use ``flow.fill`` for values (it keeps secrets to trusted pages) and
    ``flow.until`` to wait. ``person`` marks actions that need the person, ``submits``
    those that can submit a form (counted toward ``sign_in_attempts``).
    """
    if name in ACTIONS or name in MODIFIERS:
        raise ValueError(f"sign-in action {name!r} already exists")
    ACTIONS[name] = ActionSpec(parse, run, describe or (lambda _args: name), person, submits)


MODIFIERS = frozenset({"optional", "timeout"})


def parse_action(raw: object, where: str) -> Action:
    """Read one action: a mapping with one action key, plus ``optional`` and ``timeout``."""
    if not isinstance(raw, Mapping):
        raise ConfigError(f"{where} must be a mapping such as {{click: '#next'}}")
    kinds = [str(k) for k in raw if str(k) not in MODIFIERS]
    if len(kinds) != 1 or kinds[0] not in ACTIONS:
        raise ConfigError(f"{where} needs exactly one of {', '.join(sorted(ACTIONS))}")
    kind = kinds[0]
    optional = raw.get("optional", False)
    if not isinstance(optional, bool):
        raise ConfigError(f"{where}.optional must be true or false")
    timeout = raw.get("timeout")
    if timeout is not None and (
        isinstance(timeout, bool)
        or not isinstance(timeout, int | float)
        or not 0 < timeout <= MAX_TIMEOUT
    ):
        raise ConfigError(f"{where}.timeout must be seconds from 0 to {int(MAX_TIMEOUT)}")
    args = ACTIONS[kind].parse(raw[kind], f"{where}.{kind}")
    if timeout is None:  # a fixed wait takes its own length; the person gets longer
        timeout = args.get("seconds") or (PERSON_TIMEOUT if ACTIONS[kind].person else None)
    return Action(kind, dict(args), optional, float(timeout or DEFAULT_TIMEOUT))


def parse_flow(raw: object, where: str = "flow") -> tuple[Step, ...]:
    """Read ``browser.flow``: a list of steps (``page``, ``do``, ``when``, ``name``, ``repeat``)."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError(f"{where} must list sign-in steps")
    steps = []
    for index, item in enumerate(raw):
        at = f"{where}[{index}]"
        step = _mapping(item, at, {"page", "do", "when", "name", "repeat"}, {"page", "do"})
        glob = _text(step["page"], f"{at}.page")
        if "://" in glob or "?" in glob:
            raise ConfigError(f"{at}.page is a host and path glob, without scheme or query")
        actions = step["do"]
        if not isinstance(actions, list) or not actions:
            raise ConfigError(f"{at}.do must list actions")
        repeat = step.get("repeat", 1)
        if isinstance(repeat, bool) or not isinstance(repeat, int) or not 1 <= repeat <= MAX_REPEAT:
            raise ConfigError(f"{at}.repeat must be a whole number from 1 to {MAX_REPEAT}")
        when = _text(step["when"], f"{at}.when") if "when" in step else ""
        name = _text(step["name"], f"{at}.name") if "name" in step else ""
        parsed = tuple(parse_action(a, f"{at}.do[{n}]") for n, a in enumerate(actions))
        steps.append(Step(_normal_glob(glob), parsed, name, when, repeat))
    return tuple(steps)


def parse_password_entry(raw: object, where: str = "password_entry") -> str:
    """Read ``browser.password_entry`` (``auto`` or ``person``)."""
    value = "auto" if raw is None else raw
    if value not in PASSWORD_ENTRY:
        raise ConfigError(f"{where} must be one of {', '.join(PASSWORD_ENTRY)}")
    return str(value)


def page_path(url: str) -> str:
    """``url``'s host (lower case, with a port) and path: what ``page`` and ``url`` globs match."""
    parts = urlsplit(url)
    port = f":{parts.port}" if parts.port else ""
    return f"{(parts.hostname or '').lower()}{port}{parts.path or '/'}"


def _normal_glob(pattern: str) -> str:
    """A host-and-path glob with the host in lower case (paths keep their case)."""
    host, slash, path = pattern.partition("/")
    return host.lower() + slash + path


def url_matches(pattern: str, url: str) -> bool:
    """Whether a host-and-path glob matches ``url`` (``host`` alone matches its every path).

    The host (case-blind, with any port) and the path (case kept) match separately, so a
    host wildcard never reaches into the path.
    """
    host_glob, slash, path_glob = pattern.partition("/")
    parts = urlsplit(url)
    port = f":{parts.port}" if parts.port else ""
    host = f"{(parts.hostname or '').lower()}{port}"
    path = parts.path or "/"
    # `host` alone: every path; `host/`: the root only
    return fnmatch.fnmatchcase(host, host_glob.lower()) and fnmatch.fnmatchcase(
        path, "/" + path_glob if slash else "/*"
    )


ASK_FIELD_SCRIPT = """(el) => {
  const form = el.form;
  const account = /^(user(_?name)?|e-?mail|login(_?(hint|name|id))?|loginfmt|identifier)$/i;
  const names = (c) =>
    account.test(c.name || "") || account.test(c.id || "") ||
    /(^|\\s)(username|email)(\\s|$)/i.test(c.autocomplete || "") || c.type === "email";
  const accounts = form
    ? Array.from(form.elements).filter((c) => c !== el && c.value && names(c))
        .map((c) => c.value.trim())
    : [];
  return {
    tag: el.tagName.toLowerCase(),
    type: (el.type || "").toLowerCase(),
    dest: form ? form.action : "",
    method: form ? (form.getAttribute("method") || "get").toLowerCase() : "",
    accounts,
  };
}"""
"""What a box is, where its form sends it and which accounts the form names."""

CONNECTED_SCRIPT = "(el) => el.isConnected"
"""Whether the checked element is still in the page."""


@dataclass(slots=True)
class FlowRun:
    """A sign-in's steps against one browser page; ``poll`` once per page check."""

    steps: Sequence[Step]
    login: Any
    """The ``BrowserLogin``: ``trusted_page``, ``password_page``, the username and password."""
    page: Any = None
    context: Any = None
    error: type[Exception] = Exception
    window: bool = False
    trace: Callable[[str], Any] | None = None
    """Each step and action, never a value typed."""
    tell: Callable[[str], Any] | None = None
    """Messages for the person (``person``'s ``say``); the trace when unset."""
    ask: Callable[[str, bool], str] | None = None
    """``(prompt, secret) -> answer`` in the terminal; ``None`` when there is no terminal."""
    session: Callable[[], bool] | None = None
    """Whether the session cookies are there (ends a wait for the person early)."""
    deadline: float = float("inf")
    clock: Callable[[], float] = time.monotonic
    runs: dict[str, int] = field(default_factory=dict)
    answers: dict[str, str] = field(default_factory=dict, repr=False)
    protect: Callable[[str], Any] | None = None
    """Adds a secret to the outbound request guard before it is typed (``None``: none)."""
    typed_password: bool = False
    """The saved password went into a page (here or by the built-in handling): never again."""
    current: str = ""
    """The page glob of the step running now (a wait ends when the page leaves it)."""
    action: str = ""
    """Which step and action runs now (an ``ask`` answer belongs to it alone)."""
    submitted: set[str] = field(default_factory=set)
    """Shared with the built-in handling: each step run counts toward ``sign_in_attempts``."""
    handed: str = ""
    """The page handed to the person: no step acts on it until it moves on."""

    def note(self, text: str) -> None:
        """Tell the trace (``trace``) a step or action."""
        if self.trace is not None:
            self.trace(text)

    def signed_in(self) -> bool:
        """Whether the session cookies are there (``session``)."""
        return self.session is not None and self.session()

    def poll(self) -> str | None:
        """Run the step that owns the page; ``None`` when no step owns it.

        Return ``"owned"`` when a step owns the page (ran now, or ran before), or
        ``"stopped: …"`` when the sign-in cannot go on without the person.
        """
        href = str(self.page.url)
        if self.handed:
            if href == self.handed:
                return "owned"  # the person has it: a later step must not click for them
            self.handed = ""
        owned = False
        for index, step in enumerate(self.steps):
            if not url_matches(step.page, href):
                continue
            if not self.login.trusted_page(href):
                self.note(
                    f"flow {step.label(index)}: {page_path(href)} is not a trusted sign-in page"
                    " (add its host to signin_hosts)"
                )
                continue
            if step.when and not self._visible(step.when):
                continue
            key = f"{index} {href.split('?', 1)[0]}"
            if self.runs.get(key, 0) >= step.repeat:
                owned = True  # done here; a later step may still have work on this page
                continue
            limit = int(getattr(self.login, "sign_in_attempts", 0) or 0)
            submits = any(ACTIONS[a.kind].submits for a in step.actions)
            if submits and limit and len(self.submitted) >= limit:
                if self.window:
                    self.note("waiting: reached sign_in_attempts: finish signing in in the window")
                    return "owned"
                return "stopped: reached sign_in_attempts (the most submissions per renewal)"
            self.runs[key] = self.runs.get(key, 0) + 1
            if submits:
                self.submitted.add(f"flow {key} {self.runs[key]}")
            return self._run(index, step)
        return "owned" if owned else None

    def _run(self, index: int, step: Step) -> str:
        label = step.label(index)
        self.current = step.page
        self.note(f"flow {label}: on {page_path(str(self.page.url))}")
        for number, action in enumerate(step.actions):
            href = str(self.page.url)
            if not url_matches(step.page, href) or not self.login.trusted_page(href):
                self.note(f"flow {label}: moved on to {page_path(href)}")
                return "owned"
            spec = ACTIONS[action.kind]
            what = spec.describe(action.args)
            if spec.person and not self.window:
                return f"stopped: flow {label} needs the person ({what}); run auth login"
            self.note(f"flow {label}: {what}")
            self.action = f"{index}.{number} {page_path(href)}"
            try:
                spec.run(self, action.args, self._timeout(action.timeout))
            except Moved as moved:
                self.note(f"flow {label}: {moved}")
                return "owned"
            except NeedsPerson as reason:
                if self.window:
                    self.say(f"waiting: {reason}: finish in the window")
                    self.handed = href
                    return "owned"
                return f"stopped: flow {label} needs the person ({reason}); run auth login"
            except (FlowFailed, self.error) as problem:
                reason = _reason(problem)
                if action.optional:
                    self.note(f"flow {label}: skipped optional action {number + 1} ({reason})")
                    continue
                if self.window:
                    self.note(
                        f"waiting: flow {label} could not {what} ({reason}): finish in the window"
                    )
                    self.handed = href
                    return "owned"
                return f"stopped: flow {label} could not {what} ({reason})"
        return "owned"

    def say(self, text: str) -> None:
        """Tell the person (and the trace)."""
        self.note(text)
        if self.tell is not None:
            self.tell(text)

    def _timeout(self, wanted: float) -> float:
        return max(0.0, min(wanted, self.deadline - self.clock()))

    def _visible(self, selector: str) -> bool:
        try:
            return bool(self.page.locator(selector).first.is_visible())
        except self.error:
            return False

    def _gone(self, selector: str) -> bool:
        return not self._visible(selector)

    def holds(self, cond: Mapping[str, Any]) -> bool:
        """Whether a ``wait_for``/``person`` condition holds now (empty: signed in)."""
        if not cond:
            return self.signed_in()
        ((kind, target),) = cond.items()
        if kind == "selector":
            return self._visible(target)
        if kind == "gone":
            return self._gone(target)
        if kind == "url":
            return url_matches(target, str(self.page.url))
        # the browser applies host-only, path and secure rules for the page's own URL
        names = {str(c.get("name")) for c in self.context.cookies(str(self.page.url))}
        return set(target) <= names

    def until(self, cond: Mapping[str, Any], timeout: float) -> None:
        """Wait (polling the page) until ``cond`` holds; ``FlowFailed`` after ``timeout``.

        The wait gives the page back (``Moved``) once signed in or when the page leaves
        the running step, so the next step, or the end of the sign-in, takes over.
        """
        end = self.clock() + timeout
        while True:
            if self.holds(cond):
                return
            self.check_moved()
            if self.clock() >= end:
                raise FlowFailed(f"timed out after {int(timeout)} s")
            self.page.wait_for_timeout(int(POLL * 1000))

    def check_moved(self) -> None:
        """Raise ``Moved`` when the session arrived or the page left the running step."""
        if self.signed_in():
            raise Moved("signed in")
        href = str(self.page.url)
        if self.current and not (url_matches(self.current, href) and self.login.trusted_page(href)):
            raise Moved(f"moved on to {page_path(href)}")

    def resolve(self, text: str) -> str:
        """Fill ``{base_url}`` and ``{login_url}`` (not the username or password)."""
        login_url = str(self.login.login_url)
        parts = urlsplit(login_url)
        base = str(getattr(self.login, "base_url", "") or f"{parts.scheme}://{parts.netloc}")
        return text.replace("{login_url}", login_url).replace("{base_url}", base.rstrip("/"))

    def fill(
        self,
        selector: str,
        value: str,
        timeout: float,
        *,
        secret: bool = False,
        password: bool = False,
    ) -> None:
        """Type ``value`` into ``selector`` with the browser's own input.

        ``secret`` values go only into a box on an HTTPS trusted page whose form, if any,
        posts to one (``password_page``); the request guard checks what is really sent.
        """
        href = str(self.page.url)
        box = self.element(selector, timeout, secret=secret)
        self.check_box(box, href, secret=secret, password=password)
        if secret:
            if self.protect is None:
                raise FlowFailed("secrets are typed only with the request guard on")
            self.protect(value)  # every request carrying it is checked from here on
        self.still_here(box, href)
        if password:  # from here on the page may have it: never typed again
            self.typed_password = True
            self.note(FLOW_TYPED_NOTE)
        box.fill(value, timeout=_ms(timeout))
        if str(self.page.url) != href:  # the value went in, and the page moved on by itself
            raise Moved(f"moved on to {page_path(str(self.page.url))}")

    def element(self, selector: str, timeout: float, *, secret: bool = False) -> Any:
        """The element ``selector`` names on the checked document, in a trusted frame.

        The element itself, not a selector: a re-rendered form or a new page (an SSO
        redirect during the wait) has another element, and acting on a detached one
        fails rather than finding the selector on the destination page.
        """
        box = self.page.locator(selector).first.element_handle(timeout=_ms(timeout))
        if box is None:
            raise FlowFailed(f"no {selector} on the page")
        frame = box.owner_frame()
        where = str(frame.url) if frame is not None else ""
        if frame is None or (frame != self.page.main_frame and not self._frame_ok(where, secret)):
            raise FlowFailed("the box is in an embedded page that is not trusted")
        return box

    def check_box(self, box: Any, href: str, *, secret: bool, password: bool) -> None:
        """Refuse a box a value may not go into (a secret: an HTTPS form that posts it)."""
        info = box.evaluate(ASK_FIELD_SCRIPT)
        info = info if isinstance(info, dict) else {}
        if password:
            if info.get("type") != "password":
                raise FlowFailed("the password goes only into a password box")
            wanted = str(self.login.username or "").strip().lower()
            if any(str(a).strip().lower() != wanted for a in info.get("accounts") or ()):
                raise FlowFailed("the form names another account")
        if secret:
            if not self.login.password_page(href):
                raise FlowFailed("not an HTTPS trusted sign-in page")
            dest = str(info.get("dest") or "")
            method = str(info.get("method") or "")
            if dest and (method != "post" or not self.login.password_page(urljoin(href, dest))):
                raise FlowFailed("the form would send it to an untrusted page or in its URL")

    def still_here(self, box: Any, href: str) -> None:
        """Raise when the page moved, or ``box`` left it, since it was checked."""
        if str(self.page.url) != href or not box.evaluate(CONNECTED_SCRIPT):
            raise FlowFailed("the page changed while it was checked")

    def _frame_ok(self, url: str, secret: bool) -> bool:
        """Whether an embedded page may take a value (a secret: an HTTPS trusted page)."""
        return self.login.password_page(url) if secret else self.login.trusted_page(url)


def _shown(url: str) -> str:
    """A configured URL safe for a trace: no user name, password, query or fragment."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    port = f":{parts.port}" if parts.port else ""
    origin = f"{parts.scheme}://{host}{port}" if parts.scheme else ""
    return origin + parts.path


_URL = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://[^\s\"'<>]+")


def _reason(problem: Exception) -> str:
    """A failure's first line for a trace, with any URL in it cut to origin and path.

    Browser errors quote the address they failed on, query tokens and all.
    """
    text = str(problem).splitlines()[0] if str(problem) else type(problem).__name__
    return _URL.sub(lambda m: _shown(m.group(0)), text)


def _ms(timeout: float) -> int:
    """Milliseconds for Playwright, never 0 (which would mean no limit at all)."""
    return max(1, int(timeout * 1000))


def _fill(flow: FlowRun, args: Mapping[str, Any], timeout: float) -> None:
    value = str(args["value"])
    if value == "{password}":
        if not flow.login.password or flow.typed_password:
            typed = bool(flow.login.password)  # typed once already: maybe a wrong one
            if not flow.window:
                raise NeedsPerson(
                    "the password was already typed once" if typed else "no saved password"
                )
            href = str(flow.page.url)
            box = flow.element(str(args["into"]), timeout, secret=True)
            # the person's password gets the same checks as a saved one before they type
            flow.check_box(box, href, secret=True, password=True)
            flow.still_here(box, href)
            box.focus()
            # the step stops here, so nothing submits the form before the person types
            raise NeedsPerson("type the password again" if typed else "type the password")
        flow.fill(str(args["into"]), flow.login.password, timeout, secret=True, password=True)
        return
    if "{username}" in value:
        if not flow.login.username:
            raise FlowFailed("no username is set (auth login --username)")
        value = value.replace("{username}", flow.login.username)
    flow.fill(str(args["into"]), flow.resolve(value), timeout)


def _fill_text(args: Mapping[str, Any]) -> str:
    value = str(args["value"])
    shown = (
        "the password"
        if value == "{password}"
        else "the username"
        if value == "{username}"
        else "text"
    )
    return f"fill {args['into']} with {shown}"


def _bound(flow: FlowRun, selector: str, timeout: float) -> Any:
    """The element on the page the step matched; never one on a page it moved on to."""
    href = str(flow.page.url)
    box = flow.element(selector, timeout)
    flow.still_here(box, href)
    return box


def _click(flow: FlowRun, args: Mapping[str, Any], timeout: float) -> None:
    _bound(flow, str(args["into"]), timeout).click(timeout=_ms(timeout))


def _select(flow: FlowRun, args: Mapping[str, Any], timeout: float) -> None:
    _bound(flow, str(args["into"]), timeout).select_option(
        flow.resolve(str(args["value"])), timeout=_ms(timeout)
    )


def _press(flow: FlowRun, args: Mapping[str, Any], timeout: float) -> None:
    if "into" in args:
        _bound(flow, str(args["into"]), timeout).press(str(args["key"]), timeout=_ms(timeout))
    else:
        flow.page.keyboard.press(str(args["key"]))


def _goto(flow: FlowRun, args: Mapping[str, Any], timeout: float) -> None:
    url = urljoin(str(flow.page.url), flow.resolve(str(args["url"])))
    if not flow.login.trusted_page(url):
        raise FlowFailed(f"{page_path(url)} is not a trusted sign-in page")
    flow.page.goto(url, timeout=_ms(timeout))


def _wait_for(flow: FlowRun, args: Mapping[str, Any], timeout: float) -> None:
    flow.until(args, timeout)


def _wait(flow: FlowRun, args: Mapping[str, Any], timeout: float) -> None:
    seconds = float(args["seconds"])
    end = flow.clock() + min(seconds, timeout)
    while flow.clock() < end:
        flow.check_moved()
        flow.page.wait_for_timeout(int(POLL * 1000))
    if timeout < seconds:
        raise FlowFailed(f"timed out after {timeout:g} s")


def _ask(flow: FlowRun, args: Mapping[str, Any], timeout: float) -> None:
    prompt = str(args["prompt"])
    secret = bool(args["secret"])
    key = flow.action  # this step's action on this site: never another site's answer
    if key not in flow.answers:
        if flow.ask is None:
            raise NeedsPerson(f"asks for {prompt}, and there is no terminal")
        href = str(flow.page.url)
        end = flow.clock() + timeout
        answer = flow.ask(prompt, secret)
        if not answer:
            raise FlowFailed(f"no {prompt} given")
        if flow.clock() > end:  # too late for this action or the sign-in: not typed
            raise FlowFailed(f"the answer came after {timeout:g} s")
        flow.answers[key] = answer
        if str(flow.page.url) != href:  # the page moved while the terminal waited
            flow.check_moved()
            raise FlowFailed("the page changed while the answer was typed")
        timeout = flow._timeout(end - flow.clock())
    flow.fill(str(args["into"]), flow.answers[key], timeout, secret=secret)


def _person(flow: FlowRun, args: Mapping[str, Any], timeout: float) -> None:
    flow.say(f"waiting: {args['say']}")
    flow.until(args["until"], timeout)


register_action("goto", _goto_args, _goto, lambda a: f"open {_shown(str(a['url']))}")
register_action("click", _selector, _click, lambda a: f"click {a['into']}", submits=True)
register_action("fill", _fill_args, _fill, _fill_text)
register_action(
    "select",
    _fill_args,
    _select,
    lambda a: f"select an option in {a['into']}",
)
register_action("press", _press_args, _press, lambda a: f"press {a['key']}", submits=True)
register_action("wait_for", _wait_for_args, _wait_for, lambda a: f"wait for {_condition_text(a)}")
register_action("wait", _wait_args, _wait, lambda a: f"wait {a['seconds']:g} s for the page")
register_action("ask", _ask_args, _ask, lambda a: f"ask for {a['prompt']}", person=True)
register_action(
    "person",
    _person_args,
    _person,
    lambda a: f"hand over to the person until {_condition_text(a['until'])}",
    person=True,
)


__all__ = [
    "ACTIONS",
    "Action",
    "FlowFailed",
    "FlowRun",
    "NeedsPerson",
    "PASSWORD_ENTRY",
    "FLOW_TYPED_NOTE",
    "Step",
    "parse_flow",
    "parse_password_entry",
    "register_action",
    "url_matches",
]
