"""Shared behaviour for generated CLIs: configuration, argument parsing, output, exits.

Generated CLI modules declare commands and call library methods. Everything
else (where settings come from, how values are parsed and printed, which exit
code an error maps to) lives here so every generated CLI behaves the same.
"""

from __future__ import annotations

import argparse
import codecs
import contextlib
import dataclasses
import difflib
import getpass
import importlib.metadata
import io
import itertools
import json
import os
import re
import shlex
import sys
import textwrap
import time
import warnings
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, NoReturn, TextIO, override
from urllib.parse import quote, quote_plus

import yaml

from codapact import __version__
from codapact.core.certificates import (
    UntrustedCertificateError,
    parse_fingerprint,
    show_fingerprint,
)
from codapact.core.errors import (
    CodapactError,
    ConfigError,
    PlaintextError,
    PrivateAddressError,
    ResponseTooLargeError,
    TransportError,
)
from codapact.core.naming import env_variable
from codapact.core.net import (
    HttpRequest,
    HttpResponse,
    SafeHttpClient,
    is_public_literal,
)
from codapact.model.api import (
    Api,
    AuthKind,
    AuthRequirement,
    AuthScheme,
)
from codapact.model.rewrite import returns_bytes
from codapact.runtime import cli_auth, cli_tools, mcp_tools
from codapact.runtime import skill as skills
from codapact.runtime.abstractions import CallContext, Credential, Next, Secret
from codapact.runtime.arguments import NULL
from codapact.runtime.auth import (
    AuthProvider,
    ChainAuth,
    EnvAuth,
    FunctionAuthenticator,
    StaticAuth,
)
from codapact.runtime.client import DEFAULT_MAX_RESPONSE_BYTES, RuntimeClient
from codapact.runtime.credentials import cli_auth as build_cli_auth
from codapact.runtime.credentials import field_specs, field_variable, scheme_settings
from codapact.runtime.errors import (
    ApiError,
    AuthError,
    GraphQLResponseError,
    ResponseValidationError,
    ResponseValidationWarning,
    ValidationError,
)
from codapact.runtime.extensions import extension_method, load_extension
from codapact.runtime.middleware import Retry
from codapact.runtime.oauth import TokenStore, default_store
from codapact.runtime.picking import STEP, Picker, PickError, drop_keys, picker
from codapact.runtime.picking import parse as parse_picks
from codapact.runtime.profiles import ProfileIndex, ProfileStore, check_profile_name
from codapact.runtime.protocols.http import WireText
from codapact.runtime.saving import SAVE_DEST, check_destination, is_text, write_new
from codapact.runtime.terminal import wrap
from codapact.runtime.trust import KnownServers, PrivateServers, parse_origin, parse_server

EXIT_OK = 0
EXIT_API = 1
EXIT_USAGE = 2
EXIT_AUTH = 3
EXIT_TRANSPORT = 4
EXIT_INTERRUPTED = 130
EXIT_CODES = {
    EXIT_OK: "success",
    EXIT_API: "the API returned an error, or a response that breaks the contract",
    EXIT_USAGE: "usage error: unknown command or option, or invalid input",
    EXIT_AUTH: "credentials missing or rejected (HTTP 401/403)",
    EXIT_TRANSPORT: "network failure: DNS, connect, TLS, timeout, proxy",
    EXIT_INTERRUPTED: "interrupted (Ctrl-C)",
}
OUTPUT_FORMATS = ("json", "jsonl", "yaml", "table", "raw")
ALLOWING = (True, "1", "true", "yes")
"""Values that turn ``allow_private`` on."""
JSON_STYLES = ("auto", "pretty", "compact")
MUTATING_BUILTINS = frozenset(
    {
        ("auth", "login"),
        ("auth", "logout"),
        ("auth", "renew"),
        ("auth", "use"),
        ("skill", "install"),
        ("trust", "add"),
        ("trust", "allow-private"),
        ("trust", "remove"),
    }
)
"""Built-ins refused in read-only mode: they change saved logins or trust, or write files."""
ERROR_FORMATS = ("text", "json")
VALIDATION_MODES = ("strict", "warn", "off")
BUILTINS = ("describe", "doctor", "completion", "auth")
MAX_JSON_FILE = 10_000_000
MAX_LISTED_CHOICES = 8
SETTINGS_KEYS = frozenset(
    {
        "base_url",
        "timeout",
        "allow_private",
        "insecure",
        "max_response_bytes",
        "response_validation",
        "output",
        "error_format",
        "json_style",
        "defaults",
        "auth_plugin",
        "auth",
        "profile",
        "persona",
        "read_only",
        "slim",
    }
)
ALL_PERSONAS = "all"

_error_format: ContextVar[str] = ContextVar("codapact_cli_error_format", default="text")
_parse_state: ContextVar[tuple[argparse.ArgumentParser, tuple[str, ...]] | None] = ContextVar(
    "codapact_cli_parse_state", default=None
)


def json_value(text: str) -> Any:
    """Parse ``JSON`` or ``@path`` (``@-`` reads stdin) into a value.

    JSON ``null`` parses to ``NULL`` so the request sends it instead of dropping it.
    """
    if text.startswith("@"):
        source = text[1:]
        try:
            raw = (
                sys.stdin.read(MAX_JSON_FILE) if source == "-" else Path(source).read_text("utf-8")
            )
        except OSError as error:
            raise argparse.ArgumentTypeError(f"cannot read {source}: {error.strerror}") from None
        text = raw
    try:
        value = json.loads(text)
    except ValueError:
        raise argparse.ArgumentTypeError("expected JSON or @file") from None
    return NULL if value is None else value


def json_present(text: str) -> Any:
    """Parse like ``json_value`` for an option whose request cannot carry ``null``."""
    value = json_value(text)
    if value is NULL:
        raise argparse.ArgumentTypeError("null is not allowed here")
    return value


def binary_value(text: str) -> Any:
    """Parse a binary argument: ``@path`` is a file (sent with its name), ``@-`` reads stdin.

    Anything else is sent as UTF-8 text.
    """
    if text == "@-":
        return sys.stdin.buffer.read()
    if text.startswith("@"):
        path = Path(text[1:])
        if not path.is_file():
            raise argparse.ArgumentTypeError(f"cannot read {text[1:]}: no such file")
        return path
    return text


def _json_escape(error: UnicodeError) -> tuple[str, int]:
    r"""Codec error handler: write what an encoding cannot hold as JSON ``\uXXXX`` escapes.

    The result stays valid JSON inside strings (``\U0001f600`` would not be).
    """
    if not isinstance(error, UnicodeEncodeError):  # pragma: no cover - registered for encoding
        raise error
    escaped = []
    for char in error.object[error.start : error.end]:
        code = ord(char)
        if code > 0xFFFF:  # a surrogate pair, as JSON spells it
            code -= 0x10000
            escaped.append(f"\\u{0xD800 + (code >> 10):04x}\\u{0xDC00 + (code & 0x3FF):04x}")
        else:
            escaped.append(f"\\u{code:04x}")
    return "".join(escaped), error.end


JSON_ESCAPE = "codapact-json-escape"
codecs.register_error(JSON_ESCAPE, _json_escape)


def _windows_console(stream: TextIO) -> bool:  # pragma: no cover - Windows only
    """Whether ``stream`` writes to a real Windows console (not a captured handle)."""
    import ctypes
    import msvcrt

    try:
        handle = getattr(msvcrt, "get_osfhandle")(stream.fileno())  # noqa: B009 - Windows only
    except (AttributeError, OSError, ValueError, io.UnsupportedOperation):
        return False  # no file descriptor: a capture
    mode = ctypes.c_ulong()
    kernel32 = getattr(ctypes, "windll").kernel32  # noqa: B009 - Windows only
    return bool(kernel32.GetConsoleMode(handle, ctypes.byref(mode)))


def _utf8(stream: TextIO) -> TextIO:
    r"""Write UTF-8 to pipes and files, whatever the locale (cp1252 on Windows).

    JSON output with non-ASCII text must not depend on the code page of whoever
    redirects it. On Windows a real console already reports UTF-8 (PEP 528), so a
    "terminal" with a code page is a captured handle (an agent harness): it gets UTF-8
    too, unless ``PYTHONLEGACYWINDOWSSTDIO`` makes real consoles use their code page. A
    POSIX terminal keeps its locale's encoding, so what it shows stays readable, but a
    character it cannot show is written as a JSON escape (``\u202f``) instead of failing.
    """
    encoding = (getattr(stream, "encoding", None) or "").lower().replace("-", "")
    reconfigure = getattr(stream, "reconfigure", None)
    if encoding == "utf8" or reconfigure is None:  # utf-8-sig would put a BOM in pipes
        return stream
    try:
        terminal = stream.isatty()
    except ValueError:  # a closed stream
        return stream
    legacy = sys.platform == "win32" and bool(os.environ.get("PYTHONLEGACYWINDOWSSTDIO"))
    if terminal and (sys.platform != "win32" or (legacy and _windows_console(stream))):
        reconfigure(errors=JSON_ESCAPE)
    else:
        reconfigure(encoding="utf-8", errors="backslashreplace")
    return stream


def _positive_int(value: Any, name: str) -> int:
    """Parse a byte limit from a flag, environment variable, or settings file."""
    if value is None or value == "":
        return DEFAULT_MAX_RESPONSE_BYTES
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise CodapactError(f"{name} must be a whole number of bytes, not {value!r}") from None
    if number <= 0 or isinstance(value, bool):
        raise CodapactError(f"{name} must be a positive number of bytes")
    return number


def integer(text: str) -> int:
    """Parse an integer argument."""
    try:
        return int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid integer {text!r}") from None


def number(text: str) -> float:
    """Parse a numeric argument."""
    try:
        return float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid number {text!r}") from None


def compact(values: dict[str, Any]) -> dict[str, Any]:
    """Drop arguments the user did not supply; ``NULL`` becomes ``None`` (sent as null)."""
    return {
        key: None if value is NULL else value for key, value in values.items() if value is not None
    }


def emit_error(
    program: str,
    kind: str,
    message: str,
    code: int,
    err: TextIO,
    *,
    hint: str | None = None,
    details: Any = None,
    status: int | None = None,
) -> int:
    """Report a failure on ``err`` as text or one JSON object, and return ``code``."""
    if _error_format.get() == "json":
        body: dict[str, Any] = {"type": kind, "message": message, "exit_code": code}
        if status is not None:
            body["status"] = status
        if hint:
            body["hint"] = hint
        if details is not None:
            body["details"] = details
        print(json.dumps({"error": body}, ensure_ascii=False, default=str), file=err)
        return code
    print(f"{program}: {message}", file=err)
    if hint:
        print(f"{program}: hint: {hint}", file=err)
    if details is not None:
        print(json.dumps(details, indent=2, ensure_ascii=False, default=str), file=err)
    return code


class CliParser(argparse.ArgumentParser):
    """``ArgumentParser`` with friendlier failures.

    - A group run without a command prints its help instead of an error.
    - Unknown commands, choices, and options get "did you mean" suggestions, and
      long choice lists are shortened.
    - Errors honour ``--error-format json``.
    """

    @override
    def _get_option_tuples(self, option_string: str) -> list[tuple[Any, ...]]:
        """Match abbreviated options, but never a ``--clear-NAME`` flag or guarded switch.

        A prefix could clear a field, or give up a protection, the user did not name. These
        only match when written in full (an exact match never comes here). A prefix that also
        fits another option stays ambiguous, so ``--all`` never means ``--allow-overwrite``.
        """
        matches = [
            found
            for found in super()._get_option_tuples(option_string)
            if not (isinstance(found[0], argparse._StoreConstAction) and found[0].const is NULL)
        ]
        if option_string.split("=", 1)[0] == "--query":
            return []  # the old name of --extract must not pass for --query-NAME
        guarded = [m for m in matches if set(GUARDED_SWITCHES) & set(m[0].option_strings)]
        return [] if guarded == matches else matches

    @override
    def error(self, message: str) -> NoReturn:
        """Print a usage error (exit 2), or this parser's help when only the command is missing."""
        if message == "the following arguments are required: COMMAND":
            unknown = _unknown_options()
            if not unknown:
                self.print_help(sys.stdout)
                self.exit(EXIT_OK)
            message = f"unrecognized arguments: {' '.join(unknown)}"
        renamed = _renamed_option(message)
        message, hint = _improve(self, message)
        hint = renamed or hint
        program = self.prog.split(" ", 1)[0]
        if _error_format.get() != "json":
            self.print_usage(sys.stderr)
            self._print_message(f"{self.prog}: error: {message}\n", sys.stderr)
            if hint:
                self._print_message(f"{program}: hint: {hint}\n", sys.stderr)
            self.exit(EXIT_USAGE)
        emit_error(program, "usage", f"{self.prog}: {message}", EXIT_USAGE, sys.stderr, hint=hint)
        self.exit(EXIT_USAGE)


_CHOICE = re.compile(r"invalid choice: '(?P<value>[^']*)' \(choose from (?P<choices>.*)\)$")
_QUOTED = re.compile(r"'((?:[^'\\]|\\.)*)'")


def _unknown_options() -> list[str]:
    """Return option words of the current command line that no parser in the tree knows."""
    state = _parse_state.get()
    if state is None:
        return []
    root, words = state
    known = {option for action in _actions(root) for option in action.option_strings}
    found = []
    for word in words:
        if word == "--":
            break
        if word.startswith("-") and word != "-" and word.split("=", 1)[0] not in known:
            found.append(word)
    return found


def _renamed_option(message: str) -> str | None:
    """Return the hint for the global ``--query`` of older CLIs, now ``--extract``.

    Before the command name, its value is read as the command: ``invalid choice``.
    """
    state = _parse_state.get()
    words = state[1] if state is not None else []
    choice = _CHOICE.search(message)
    if message.startswith("argument COMMAND: ") and choice is not None:
        old = ("--query", choice.group("value")) in itertools.pairwise(words)
    else:
        unknown = message.removeprefix("unrecognized arguments: ")
        old = unknown != message and any(w.split("=", 1)[0] == "--query" for w in unknown.split())
    return "the global option --query is now --extract" if old else None


def selected(parser: argparse.ArgumentParser, args: argparse.Namespace) -> argparse.ArgumentParser:
    """Return the innermost subcommand parser that ``args`` selected."""
    here = parser
    while (action := cli_tools.subcommands(here)) is not None:
        name = getattr(args, action.dest, None)
        if name not in action.choices:
            break
        here = action.choices[name]
    return here


def _improve(parser: argparse.ArgumentParser, message: str) -> tuple[str, str | None]:
    """Add suggestions to argparse's message and shorten long choice lists."""
    found = _CHOICE.search(message)
    if found:
        value = found.group("value")
        listed_text = found.group("choices")
        # Python 3.13 quotes each choice; 3.14 lists them bare.
        choices = _QUOTED.findall(listed_text) or [c for c in listed_text.split(", ") if c]
        close = difflib.get_close_matches(value, choices, n=3, cutoff=0.6)
        close += [c for c in choices if value and value in c and c not in close][: 3 - len(close)]
        head = message[: found.start()]
        if len(choices) > MAX_LISTED_CHOICES:
            listed = f"{len(choices)} choices; see {parser.prog} --help"
        else:
            listed = "choose from " + ", ".join(choices)
        hint = f"did you mean {' or '.join(repr(c) for c in close)}?" if close else None
        return f"{head}invalid choice: {value!r} ({listed})", hint
    if message.startswith("unrecognized arguments: "):
        unknown = [w for w in message.removeprefix("unrecognized arguments: ").split() if w]
        options = sorted({o for a in _actions(parser) for o in a.option_strings})
        hints = []
        for word in unknown:
            if word.startswith("-"):
                close = difflib.get_close_matches(word.split("=", 1)[0], options, n=2, cutoff=0.7)
                hints += [f"{' or '.join(close)} instead of {word}"] if close else []
        if hints:
            return message, "did you mean " + "; ".join(hints) + "?"
        return message, f"run '{parser.prog} --help' for usage and examples"
    return message, None


@dataclass(frozen=True, slots=True)
class CliRuntime:
    """Settings resolution and command execution for one generated program."""

    program: str
    env_prefix: str
    environ: dict[str, str] | None = None
    version: str = ""
    api_name: str = ""
    api_version: str = ""
    model: Callable[[], Api] | None = None
    auth_plugin: str = ""
    """Default ``package.module:factory`` auth plugin (``cli.auth_plugin`` in codapact.yaml)."""
    auth_config: Mapping[str, Mapping[str, Any]] | None = None
    """Per-scheme OAuth defaults baked in at generation (``cli.auth`` in codapact.yaml)."""
    distribution: str = ""
    """Installed distribution name; its metadata version wins over ``version``."""
    previous_programs: tuple[str, ...] = ()
    """Earlier program names (``cli.previous_programs``): their saved logins, settings
    file, and profiles keep working after a rename."""
    protocols: Mapping[str, Any] | None = None
    """Custom protocol handlers the generated client registers (used by ``doctor``)."""
    extensions: tuple[str, ...] = ()
    """``package.module:factory`` CLI extensions (``cli.extensions``): extra global options,
    call hooks, and ``describe`` notes; see ``codapact.runtime.extensions``."""
    skill: str = ""
    """Package that ships an agent skill in ``skill/`` (``cli.skill``); enables the
    ``skill`` command. Empty when the CLI ships no skill."""
    personas: Mapping[str, Mapping[str, Any]] | None = None
    """Curated views of the commands (``cli.personas``): name to ``description`` and the
    ``operations`` it shows. Commands outside the active personas are hidden, not removed."""
    default_persona: str = ""
    """Persona used when neither ``--persona``, the environment, nor the settings file
    picks one (``cli.default_persona``); empty shows every command."""
    slim: tuple[str, ...] = ()
    """Boilerplate keys ``--slim`` drops from results at any depth (``cli.slim``): links,
    avatars, icons. Empty leaves ``--slim`` without effect."""
    mcp: Mapping[str, Any] | None = None
    """``cli.mcp`` settings (``access``, ``tools``, ``instructions``); enables the ``mcp``
    command. ``None`` when the CLI ships no MCP server."""
    unattended: bool = False
    """Never ask on the terminal: a server's input and output belong to its client."""

    @staticmethod
    def secret_prompt(label: str) -> str:
        """Ask for a secret on the terminal without echoing it."""
        try:
            return getpass.getpass(label, stream=sys.stderr)
        except EOFError:
            raise AuthError("input ended before an answer; nothing was changed") from None

    @staticmethod
    def prompt(label: str) -> str:
        """Ask for a value on the terminal (the label goes to stderr, like ``getpass``)."""
        sys.stderr.write(label)
        sys.stderr.flush()
        line = sys.stdin.readline()
        if not line:  # end of input is no answer: change nothing
            raise AuthError("input ended before an answer; nothing was changed")
        return line.rstrip("\n")

    def loaded_extensions(self) -> list[Any]:
        """Return the CLI extension objects (built afresh on each call)."""
        return [load_extension(spec, self) for spec in self.extensions]

    @property
    def program_version(self) -> str:
        """Return the installed distribution's version, else the generated ``version``.

        Packaging may set the release version outside the generated code (for example a
        hand-written ``pyproject.toml`` that release tooling bumps), so the installed
        metadata is the source of truth when it exists.
        """
        if self.distribution:
            try:
                return importlib.metadata.version(self.distribution)
            except importlib.metadata.PackageNotFoundError:
                pass
        return self.version

    @property
    def env(self) -> dict[str, str]:
        """Return the environment mapping in effect."""
        return self.environ if self.environ is not None else dict(os.environ)

    # ------------------------------------------------------------ parser

    def parser(
        self,
        *,
        description: str = "",
        epilog: str = "",
        examples: Sequence[str] = (),
    ) -> CliParser:
        """Return the root parser with global options, ``--version``, and a full epilog."""
        parser = CliParser(
            prog=self.program,
            description=description,
            epilog=self.epilog(epilog, examples),
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        parser.add_argument(
            "--version",
            "-V",
            action="version",
            version=self.version_line(),
            help="print the program and API version and exit",
        )
        self.add_global_options(parser)
        return parser

    def version_line(self) -> str:
        """Return ``program version (API version; codapact version)``."""
        api = f"{self.api_name} {self.api_version}".strip()
        parts = [p for p in (api, f"codapact {__version__}") if p]
        return f"{self.program} {self.program_version or '0.0.0'} ({'; '.join(parts)})"

    def epilog(self, credentials: str = "", examples: Sequence[str] = ()) -> str:
        """Return the root help epilog: examples, credentials, settings, exit codes."""
        p, e = self.program, self.env_prefix
        lines = ["examples:"]
        lines += [f"  {example}" for example in examples]
        lines += [
            f"  {p} describe                  list every command as JSON (for agents)",
            f"  {p} doctor                    check settings, credentials, connectivity, login",
            f"  {p} completion bash|zsh|fish|powershell",
            *([f"  {p} skill install --dir ~/.agents/skills"] if self.skill else []),
            "",
        ]
        if credentials:
            lines += [credentials.rstrip(), ""]
        variables = ", ".join(
            f"{e}_{name}"
            for name in (
                "BASE_URL",
                "TIMEOUT",
                "ALLOW_PRIVATE",
                "INSECURE",
                "RESPONSE_VALIDATION",
                "OUTPUT",
                "ERROR_FORMAT",
            )
        )
        lines += [
            "settings: flags, then environment, then a settings file:",
            f"  --config FILE (default $XDG_CONFIG_HOME/{p}/config.json)",
            textwrap.fill(
                variables, width=78, initial_indent="environment: ", subsequent_indent="  "
            ),
            "",
            "exit codes:",
            *(f"  {code:<4}{text}" for code, text in EXIT_CODES.items()),
        ]
        return "\n".join(lines)

    def add_global_options(
        self,
        parser: argparse.ArgumentParser,
        *,
        hidden: bool = False,
        shadow: Iterable[str] = (),
    ) -> None:
        """Add options accepted before or after the command name.

        Defaults are suppressed so a value given before the command is not reset by
        the subcommand's parser; readers use ``getattr`` with a fallback. ``hidden``
        keeps them working on subcommands without repeating them in every help page.

        ``shadow`` names options whose ``--NAME`` belongs to an API parameter of the
        command being built; there the global option is given before the command name
        (its short form, if any, still works after it).
        """
        e = self.env_prefix
        shadowed = frozenset(shadow)

        def text(value: str) -> str:
            return argparse.SUPPRESS if hidden else value

        group = parser.add_argument_group("global options")
        keep = argparse.SUPPRESS

        def option(flag: str, *shorts: str, **kwargs: Any) -> None:
            name = flag.removeprefix("--")
            dest = name.replace("-", "_")
            strings = list(shorts) if name in shadowed else [flag, *shorts]
            if strings:
                group.add_argument(*strings, dest=dest, **kwargs)

        option(
            "--output",
            "-o",
            choices=OUTPUT_FORMATS,
            default=keep,
            help=text(f"output format (default: json; env {e}_OUTPUT)"),
        )
        option(
            "--extract",
            default=keep,
            metavar="PATH",
            help=text("print only this part of the result, e.g. items[].name ([].name with --all)"),
        )
        option(
            "--pick",
            default=keep,
            metavar="KEYS",
            help=text("keep only these keys of each result object, e.g. number,title,user.login"),
        )
        option(
            "--dry-run",
            action="store_true",
            default=keep,
            help=text("print the HTTP request instead of sending it (credentials masked)"),
        )
        option(
            "--verbose",
            "-v",
            action="store_true",
            default=keep,
            help=text("log each HTTP request and response status to stderr"),
        )
        option(
            "--error-format",
            choices=ERROR_FORMATS,
            default=keep,
            help=text(
                f"errors on stderr as text (default) or one JSON object (env {e}_ERROR_FORMAT)"
            ),
        )
        option("--base-url", default=keep, help=text(f"API base URL (env {e}_BASE_URL)"))
        option(
            "--timeout",
            type=number,
            default=keep,
            help=text(f"request timeout in seconds (env {e}_TIMEOUT)"),
        )
        option(
            "--profile",
            default=keep,
            metavar="NAME",
            help=text(f"saved-login profile to use (env {e}_PROFILE; default: auth use)"),
        )
        option(
            "--config", default=keep, metavar="FILE", help=text("settings file (default: XDG dir)")
        )
        if self.personas:
            group.add_argument(
                "--persona",
                default=keep,
                metavar="NAME[,NAME]",
                help=text(
                    f"show only these personas' commands; {ALL_PERSONAS} shows every command "
                    f"(env {e}_PERSONA; list: {self.program} personas)"
                ),
            )
        option(
            "--read-only",
            action="store_true",
            default=keep,
            help=text(f"refuse every command that changes data (env {e}_READ_ONLY)"),
        )
        if self.slim:
            listed = ", ".join(self.slim[:4]) + (", ..." if len(self.slim) > 4 else "")
            option(
                "--slim",
                action="store_true",
                default=keep,
                help=text(
                    f"drop boilerplate fields ({listed}) from results (env {e}_SLIM)"
                ).replace("%", "%%"),
            )
        option(
            "--allow-private",
            action="store_true",
            default=keep,
            help=text(
                f"allow plain HTTP and private addresses, on any server (env {e}_ALLOW_PRIVATE)"
            ),
        )
        option(
            "--insecure",
            action="store_true",
            default=keep,
            help=text(
                "skip certificate validation, so anyone on the network path can pose as the "
                f"server (env {e}_INSECURE)"
            ),
        )
        option(
            "--response-validation",
            choices=VALIDATION_MODES,
            default=keep,
            help=text("on a response that breaks the contract: fail, warn (default), or ignore"),
        )
        for extension in self.loaded_extensions():
            add_options = extension_method(extension, "add_options")
            if add_options is not None:
                add_options(group, hidden)
        # Last, and with its own ``dest``: an extension that already has --save keeps it.
        if "save" not in shadowed and "--save" not in parser._option_string_actions:
            group.add_argument(
                "--save",
                dest=SAVE_DEST,
                default=keep,
                metavar="FILE",
                help=text(
                    "write the result to this new file instead of printing it; the way to "
                    "download a file (an existing file is never replaced)"
                ),
            )

    def saves_files(self) -> bool:
        """Whether ``--save`` is the built-in option, not one an extension defines."""
        if not self.extensions:
            return True
        parser = argparse.ArgumentParser(add_help=False)
        self.add_global_options(parser)
        return any(action.dest == SAVE_DEST for action in parser._actions)

    def global_help(self) -> str:
        """Return the reminder of global options shown on every command's help."""
        options = (
            f"-o/--output {{{','.join(OUTPUT_FORMATS)}}}, --extract PATH, --pick KEYS, "
            "--dry-run, -v/--verbose, "
            "--error-format {text,json}, --base-url URL, --timeout SECONDS, --profile NAME, "
            "--config FILE, "
            "--allow-private, --insecure, --response-validation {strict,warn,off}, --save FILE"
        )
        body = textwrap.fill(
            options,
            width=76,
            initial_indent="  ",
            subsequent_indent="  ",
            break_on_hyphens=False,
            break_long_words=False,
        )
        return f"global options (details: {self.program} --help):\n{body}"

    def command_epilog(
        self,
        examples: Sequence[str],
        shadows: Sequence[str] = (),
        *,
        returns_file: bool = False,
    ) -> str:
        """Return a command's help epilog: examples, then the global options reminder.

        ``shadows`` names global options whose plain flag is an API parameter here;
        ``returns_file`` says that the result is bytes, which may not be printable.
        """
        lines = ["examples:", *(f"  {example}" for example in examples), ""] if examples else []
        if returns_file:
            how = "--save FILE COMMAND ..." if self.saves_files() else "-o raw COMMAND ... > FILE"
            note = f"Returns a file: download it with {self.program} {how}"
            lines += [textwrap.fill(note, width=78, break_on_hyphens=False), ""]
        if shadows:
            mine = ", ".join(f"--{name}" for name in shadows)
            one = len(shadows) == 1
            note = (
                f"{mine} {'is an API parameter' if one else 'are API parameters'} of this "
                f"command; give the global {'option' if one else 'options'} before the "
                "command name."
            )
            lines += [textwrap.fill(note, width=78, break_on_hyphens=False), ""]
        return "\n".join([*lines, self.global_help()])

    def add_builtins(self, commands: argparse._SubParsersAction[Any]) -> None:
        """Add ``describe``, ``doctor``, and ``completion`` unless the API uses the name."""
        taken = set(commands.choices)
        if "describe" not in taken:
            sub = commands.add_parser(
                "describe",
                help="describe commands as JSON: arguments, types, flags (for agents and scripts)",
                description="Print a machine-readable description of every command, or of "
                "the commands and groups named: tasks add projects list describes both.",
            )
            sub.add_argument(
                "words",
                nargs="*",
                metavar="COMMAND",
                help="commands or groups, e.g. pets list, or several: pets list pets get",
            )
            sub.add_argument(
                "--brief",
                action="store_true",
                help="only command names, summaries, and usage lines",
            )
            sub.add_argument(
                "--schemas",
                action="store_true",
                help="include JSON argument and output JSON Schemas for every command "
                "(a command named in full always has its argument schemas)",
            )
            self.add_global_options(sub, hidden=True)
            sub.set_defaults(builtin="describe")
        if "doctor" not in taken:
            sub = commands.add_parser(
                "doctor",
                help="check settings, credentials, connectivity, and that the login works",
                description="Diagnose configuration problems and make one signed-in call to "
                "prove the server accepts the credential. Exits 0 when ready, 3 when "
                "credentials are missing or rejected, 4 when the API is unreachable, and 1 "
                "when another check fails.",
            )
            sub.add_argument(
                "--offline", action="store_true", help="skip the network and login checks"
            )
            self.add_global_options(sub, hidden=True)
            sub.set_defaults(builtin="doctor")
        if "completion" not in taken:
            sub = commands.add_parser(
                "completion",
                help="print a shell completion script",
                description="Print a completion script. Example: "
                f'eval "$({self.program} completion bash)"',
            )
            sub.add_argument("shell", choices=cli_tools.SHELLS)
            sub.set_defaults(builtin="completion")
        if "trust" not in taken:
            self._add_trust_commands(commands)
        if self.skill and "skill" not in taken:
            self._add_skill_commands(commands)
        if self.mcp is not None and "mcp" not in taken:
            mcp_tools.add_mcp_commands(
                commands, self.program, self.mcp, lambda p: self.add_global_options(p, hidden=True)
            )
        if self.personas and "personas" not in taken:
            sub = commands.add_parser(
                "personas",
                help="list personas: curated views of the commands (choose with --persona)",
                description="List the personas this CLI offers. Each shows the commands for "
                "one kind of work and hides the rest from help, describe and completion; "
                "hidden commands still run. Choose with --persona NAME[,NAME], "
                f'{self.env_prefix}_PERSONA, or "persona" in the settings file; '
                f"{ALL_PERSONAS} shows every command.",
            )
            self.add_global_options(sub, hidden=True)
            sub.set_defaults(builtin="personas")
        if "auth" not in taken:
            cli_auth.add_auth_commands(
                commands, self.program, lambda p: self.add_global_options(p, hidden=True)
            )

    def _add_skill_commands(self, commands: argparse._SubParsersAction[Any]) -> None:
        p = self.program
        group = commands.add_parser(
            "skill",
            help="show or install the agent skill that ships with this CLI",
            description="This CLI ships an agent skill (a SKILL.md folder) that matches its "
            f"version. Example: {p} skill install --dir ~/.agents/skills",
        )
        actions = group.add_subparsers(dest="skill_action", metavar="ACTION", required=True)
        show = actions.add_parser(
            "show", help="print the skill's SKILL.md", description="Print the skill's SKILL.md."
        )
        show.set_defaults(builtin="skill")
        install = actions.add_parser(
            "install",
            help="copy the skill into a skills directory",
            description="Copy the skill folder to DIR/NAME/, where NAME is the skill's name. "
            "Rerun after an update to refresh it: an unmodified copy is replaced; a copy "
            "with local changes, or a folder this CLI did not install, needs --force. "
            f"Examples: {p} skill install --dir ~/.agents/skills; "
            f"{p} skill install --dir ~/.claude/skills",
        )
        install.add_argument(
            "--dir",
            required=True,
            metavar="DIR",
            dest="skill_dir",
            help="skills directory to install into (created if missing; ~ is expanded)",
        )
        install.add_argument(
            "--force", action="store_true", help="replace a modified or foreign copy"
        )
        for sub in (show, install):
            self.add_global_options(sub, hidden=True)
        install.set_defaults(builtin="skill")

    def _add_trust_commands(self, commands: argparse._SubParsersAction[Any]) -> None:
        p = self.program
        group = commands.add_parser(
            "trust",
            help="list, add or remove servers you accepted (certificate, private address)",
            description="Servers whose certificate this CLI trusts by its fingerprint although "
            "the operating system does not, such as a self-signed one, and servers it may "
            "reach at a private address. On a terminal, a command that meets such a server "
            "offers to accept it.",
        )
        actions = group.add_subparsers(dest="trust_action", metavar="ACTION", required=True)
        found = actions.add_parser(
            "list",
            help="list accepted servers",
            description="List accepted certificates with their fingerprints, and the servers "
            "allowed to have a private address.",
        )
        add = actions.add_parser(
            "add",
            help="trust one certificate for one server",
            description="Connect to this server, show its certificate's fingerprint, and ask "
            "whether to trust it, in place of the one accepted before. This needs a terminal. "
            "A script names the fingerprint instead, taken from the server itself, not from an "
            "error message: openssl x509 -in CERT.pem -noout -fingerprint -sha256. "
            f"Examples: {p} trust add nas.lan:8443; {p} trust add nas.lan:8443 AA:BB:...",
        )
        private = actions.add_parser(
            "allow-private",
            help="allow one server to have a private address",
            description="Allow this CLI to reach this server at a private address, such as "
            "192.168.1.5, without --allow-private. An http:// URL also allows plain HTTP "
            "to it, which anyone on the network can read. "
            f"Example: {p} trust allow-private https://nas.lan:8443",
        )
        private.add_argument("server", metavar="URL", help="the server's URL; a path is ignored")
        remove = actions.add_parser(
            "remove",
            help="forget what you accepted for a server",
            description="Forget the certificate accepted for a server, and the permission to "
            "reach it at a private address.",
        )
        add.add_argument("server", metavar="HOST[:PORT]", help="the server; port 443 if omitted")
        remove.add_argument("server", metavar="SERVER", help="HOST[:PORT] or URL, as listed")
        add.add_argument(
            "fingerprint",
            metavar="FINGERPRINT",
            nargs="?",
            help="SHA-256, 64 hex digits, to trust without a question",
        )
        for sub in (found, add, private, remove):
            self.add_global_options(sub, hidden=True)
            sub.set_defaults(builtin="trust")

    def _trust(self, args: argparse.Namespace, fmt: str, out: TextIO) -> int:
        known = self.known_servers()
        result: Any
        if args.trust_action == "list":
            result = [
                {
                    "server": name,
                    "kind": "certificate",
                    "fingerprint": show_fingerprint(entry.sha256),
                    "accepted": entry.accepted,
                }
                for name, entry in known.all().items()
            ] + [
                {"server": name, "kind": "private address", "accepted": accepted}
                for name, accepted in self.private_servers().all().items()
            ]
            if self.output_format(args, "table" if out.isatty() else "json") == "table":
                # A fingerprint is compared in full, and table cells are cut short.
                for row in result:
                    when = row["accepted"] or "on an unknown date"
                    out.write(f"{row['server']}  ({row['kind']} accepted {when})\n")
                    if "fingerprint" in row:
                        out.write(f"  {row['fingerprint']}\n")
                return EXIT_OK
        else:
            change = {
                "add": partial(self._trust_certificate, args, known),
                "allow-private": partial(self._allow_private, args),
                "remove": partial(self._forget_server, args, known),
            }[args.trust_action]
            result = change() | ({"dry_run": True} if getattr(args, "dry_run", False) else {})
        render(result, fmt if fmt != "table" else "json", out, compact=self.compact_json(args, out))
        return EXIT_OK

    def _trust_certificate(self, args: argparse.Namespace, known: KnownServers) -> dict[str, Any]:
        """Run ``trust add`` and say what changed."""
        server = parse_origin(args.server)
        named = args.fingerprint
        sha256 = parse_fingerprint(named) if named is not None else ""
        if known.path is None:  # it would be forgotten when this command ends
            raise self._not_saved("accepted certificates", "accept its certificate there")
        dry_run = getattr(args, "dry_run", False)
        if named is None:
            return self._trust_presented(args, known, server, ask=not dry_run and self._can_ask())
        before = known.accepted(server) if dry_run else known.add(server, sha256)
        result = {"server": server, "fingerprint": show_fingerprint(sha256)}
        if before is not None and before != sha256:
            result["replaced"] = show_fingerprint(before)
        return result

    def _trust_presented(
        self, args: argparse.Namespace, known: KnownServers, server: str, *, ask: bool
    ) -> dict[str, Any]:
        """Offer the certificate ``server`` presents now; refused, it is an error."""
        settings = self._file_settings(getattr(args, "config", None))
        options: dict[str, Any] = {}
        self._resolve_timeout(args, settings, options)
        self._resolve_private(args, settings, options, asking=ask)
        before = known.accepted(server)
        client = SafeHttpClient(
            allow_private=bool(options.get("allow_private")),
            timeout=_connect_timeout(options),
            trust=self.known_servers(ask=self._ask_certificate if ask else None),
            private=options["private_access"],
        )
        client.reach(f"https://{server}")
        after = known.accepted(server)
        if after is None or after == before:
            return {"server": server, "unchanged": "its certificate is already trusted"}
        result = {"server": server, "fingerprint": show_fingerprint(after)}
        if before is not None:
            result["replaced"] = show_fingerprint(before)
        return result

    def _allow_private(self, args: argparse.Namespace) -> dict[str, Any]:
        """Run ``trust allow-private``."""
        server = parse_server(args.server)
        if is_public_literal(server):
            raise CodapactError(f"{server} is a public address; only a private one needs this")
        servers = self.private_servers()
        if servers.path is None:
            raise self._not_saved("allowed private servers", "allow it there")
        if not getattr(args, "dry_run", False):
            servers.add(server)
        return {"server": server, "private_address": "allowed"}

    def _not_saved(self, what: str, there: str) -> ConfigError:
        return ConfigError(
            f"{what} are not saved with {self.env_prefix}_CREDENTIAL_STORE=memory; use another "
            f"store, or run the command that needs the server on a terminal and {there}"
        )

    def _forget_server(self, args: argparse.Namespace, known: KnownServers) -> dict[str, Any]:
        """Run ``trust remove``: without a scheme, forget the server over HTTPS and HTTP."""
        text = args.server.strip()
        urls = [text] if "://" in text else [f"https://{text}", f"http://{text}"]
        servers = [parse_server(url) for url in urls]
        private = self.private_servers()
        known.all()  # a damaged list stops the command before anything is gone
        private.all()
        dry_run = getattr(args, "dry_run", False)
        name = servers[0].partition("://")[2]
        result: dict[str, Any] = {"server": name if len(servers) > 1 else servers[0]}
        gone = [s for s in servers if (private.allows(s) if dry_run else private.remove(s))]
        if servers[0].startswith("https:"):
            before = known.accepted(name) if dry_run else known.remove(name)
            if before is not None:
                result["removed"] = show_fingerprint(before)
        if gone:
            result["private_address"] = "no longer allowed"
        elif "removed" not in result:
            raise CodapactError(
                f"no certificate is accepted for {result['server']}, and no private address"
            )
        return result

    def _skill(self, args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
        try:
            bundle = skills.bundled(self.skill, self.program)
            if args.skill_action == "show":
                out.write(bundle.text if bundle.text.endswith("\n") else bundle.text + "\n")
                return EXIT_OK
            result = skills.install(
                bundle,
                args.skill_dir,
                program=self.program,
                version=self.program_version,
                force=args.force,
                dry_run=bool(getattr(args, "dry_run", False)),
            )
        except skills.SkillError as error:
            return emit_error(self.program, "skill", str(error), EXIT_API, err)
        fmt = self.output_format(args)
        render(result, fmt if fmt != "table" else "json", out, compact=self.compact_json(args, out))
        return EXIT_OK

    # ------------------------------------------------------------ settings

    def require(self, args: argparse.Namespace, dest: str, label: str) -> None:
        """Fail with a usage error when a required positional argument is missing."""
        if getattr(args, dest, None) is None:
            raise CodapactError(f"missing required argument {label}")

    def add_clear_option(
        self,
        parser: argparse.ArgumentParser,
        group: argparse._MutuallyExclusiveGroup,
        flag: str,
        dest: str,
        target: str,
    ) -> None:
        """Add ``--clear-NAME``, which sends JSON null for ``target``, to its group.

        Skipped when the command already has ``flag``, or an option it abbreviates (a
        ``cli.extensions`` option): an extension never stops the CLI from starting, and
        a shortened extension option keeps its meaning.
        """
        if any(option.startswith(flag) for option in parser._option_string_actions):
            if parser.usage:  # drop the alternative the usage line offers
                start = parser.usage.find(f"({target} ")
                end = parser.usage.find(f" | {flag})", start)
                if start >= 0 and end >= 0:
                    tail = end + len(f" | {flag})")
                    parser.usage = (
                        parser.usage[:start] + parser.usage[start + 1 : end] + parser.usage[tail:]
                    )
            return
        group.add_argument(
            flag, dest=dest, action="store_const", const=NULL, help=f"send null for {target}"
        )

    def add_confirm_option(self, parser: argparse.ArgumentParser) -> None:
        """Add ``--yes`` to a destructive command."""
        parser.add_argument("--yes", "-y", action="store_true", help="do not ask for confirmation")

    def confirm(self, args: argparse.Namespace, label: str) -> None:
        """Ask before a destructive command; refuse without an answer unless ``--yes``."""
        if getattr(args, "yes", False) or getattr(args, "dry_run", False):
            return
        refusal = f"{label} is destructive; pass --yes to run it"
        if not sys.stdin.isatty():
            raise CodapactError(refusal)
        try:
            answer = input(f"Run {label}? [y/N] ")
        except EOFError:  # nobody to answer: the Windows null device claims to be a terminal
            raise CodapactError(refusal) from None
        if answer.strip().lower() not in {"y", "yes"}:
            raise CodapactError("cancelled")

    def _switch(self, args: argparse.Namespace, key: str, default: bool = False) -> bool:
        """An on/off setting: the flag, then ``<PREFIX>_<KEY>``, the settings file, ``default``."""
        file_settings = self._file_settings(getattr(args, "config", None))
        value, where = self._setting(args, file_settings, key)
        env_key = f"{self.env_prefix}_{key.upper()}"
        if value is None and env_key in self.env:
            value, where = self.env[env_key], f"env {env_key}"  # set but empty
        elif value is None and key in file_settings:
            value, where = file_settings[key], "settings file"  # null
        if value is None or value is False or value is True:
            if value is None and where != "default":
                raise CodapactError(f"{key} ({where}) must be true or false")
            return default if value is None else value
        return _on_off(value, key, where)

    def _guard_read_only(self, args: argparse.Namespace) -> None:
        """Refuse a command that changes data when read-only mode is on (dry runs pass)."""
        meta = getattr(args, "meta", None) or {}
        on = self._switch(args, "read_only")  # a bad value fails even for reads
        if meta.get("read_only", False) or getattr(args, "dry_run", False):
            return
        if on:
            words = getattr(args, "command_words", "") or meta.get("operation", "")
            raise CodapactError(
                f"{words} changes data and read-only mode is on (--read-only, "
                f"{self.env_prefix}_READ_ONLY or read_only in the settings file); "
                "--dry-run shows the request without sending it"
            )

    def _guard_saved_state(self, builtin: str, args: argparse.Namespace) -> None:
        """Refuse built-ins that change saved logins or files when read-only mode is on."""
        action = getattr(args, f"{builtin}_action", None)
        if builtin == "skill" and getattr(args, "dry_run", False):
            return  # skill install --dry-run only shows what it would write
        if (builtin, action) in MUTATING_BUILTINS and self._switch(args, "read_only"):
            raise CodapactError(
                f"{builtin} {action} changes saved state and read-only mode is on "
                f"(--read-only, {self.env_prefix}_READ_ONLY or read_only in the settings file)"
            )

    def add_paging_options(self, parser: argparse.ArgumentParser) -> None:
        """Add options for paginated commands."""
        parser.add_argument("--all", action="store_true", help="fetch every page")
        parser.add_argument("--max-items", type=integer, help="stop after N items with --all")

    def _setting(
        self, args: argparse.Namespace, file_settings: dict[str, Any], key: str
    ) -> tuple[Any, str]:
        env_key = f"{self.env_prefix}_{key.upper()}"
        value = getattr(args, key, None)
        if value is not None:
            return value, "flag --" + key.replace("_", "-")
        if self.env.get(env_key):
            return self.env[env_key], f"env {env_key}"
        if file_settings.get(key) is not None:
            return file_settings[key], "settings file"
        return None, "default"

    def resolve(
        self, args: argparse.Namespace, err: TextIO | None = None
    ) -> tuple[dict[str, Any], dict[str, str]]:
        """Resolve client options and where each came from: flag, env, file, default.

        Skipped certificate validation is announced on ``err`` (default: stderr), before an
        auth plugin can send anything.
        """
        file_settings = self._file_settings(getattr(args, "config", None))
        options: dict[str, Any] = {}
        sources: dict[str, str] = {}
        profile, profile_source = self.profile(args, file_settings)
        saved = self.profiles().settings(profile)
        base_url, sources["base_url"] = self._setting(args, file_settings, "base_url")
        if sources["base_url"] in ("settings file", "default") and saved.get("base_url"):
            base_url, sources["base_url"] = saved["base_url"], f"profile {profile}"
        if base_url:
            options["base_url"] = _site_url(str(base_url))
        else:
            sources["base_url"] = "contract"
        sources["timeout"] = self._resolve_timeout(args, file_settings, options)
        # Accepting a server saves it, which read-only mode rules out.
        asking = not self._switch(args, "read_only") and self._can_ask()
        sources["allow_private"] = self._resolve_private(
            args, file_settings, options, asking=asking
        )
        insecure, sources["insecure"] = self._setting(args, file_settings, "insecure")
        if insecure is not None and _on_off(insecure, "insecure", sources["insecure"]):
            options["insecure"] = True
            self._warn_insecure(args, err or sys.stderr)
        options["trust"] = self.known_servers(ask=self._ask_certificate if asking else None)
        limit, sources["max_response_bytes"] = self._setting(
            args, file_settings, "max_response_bytes"
        )
        options["max_response_bytes"] = _positive_int(limit, "max_response_bytes")
        mode, sources["response_validation"] = self._setting(
            args, file_settings, "response_validation"
        )
        mode = mode or "warn"
        if mode not in VALIDATION_MODES:
            raise CodapactError("response validation must be strict, warn, or off")
        options["response_validation"] = mode
        plugin, sources["auth_plugin"] = self._setting(args, file_settings, "auth_plugin")
        if not plugin and self.auth_plugin:
            plugin, sources["auth_plugin"] = self.auth_plugin, "generated default"
        sources["profile"] = f"{profile} (from {profile_source})"
        usernames = {
            key.removeprefix("username."): value
            for key, value in saved.items()
            if key.startswith("username.")
        }
        options["auth"] = self.credentials(
            options, file_settings, str(plugin or ""), profile, usernames
        )
        return options, sources

    def _resolve_timeout(
        self, args: argparse.Namespace, file_settings: dict[str, Any], options: dict[str, Any]
    ) -> str:
        """Put the timeout, if one is set, in ``options``; return where it came from."""
        timeout, source = self._setting(args, file_settings, "timeout")
        if timeout:
            try:
                options["timeout"] = float(timeout)
            except ValueError:
                raise CodapactError(
                    f"timeout must be a number of seconds, not {timeout!r}"
                ) from None
        return source

    def _resolve_private(
        self,
        args: argparse.Namespace,
        file_settings: dict[str, Any],
        options: dict[str, Any],
        *,
        asking: bool,
    ) -> str:
        """Put which private servers may be reached in ``options``; return its source."""
        allow_private, source = self._setting(args, file_settings, "allow_private")
        if allow_private in ALLOWING:
            options["allow_private"] = True
        options["private_access"] = (
            self.private_servers(ask=self._ask_private if asking else None)
            if allow_private is None
            else PrivateServers(None)  # an explicit "false" also rules out the saved servers
        )
        return source

    def profiles(self) -> ProfileIndex:
        """Return the list of saved-login profiles and the default one."""
        memory = self.env.get(f"{self.env_prefix}_CREDENTIAL_STORE", "").lower() == "memory"
        return ProfileIndex(None if memory else self._state_path("profiles.json"))

    def known_servers(
        self, ask: Callable[[UntrustedCertificateError], bool] | None = None
    ) -> KnownServers:
        """Return the servers whose certificate was accepted for this program."""
        memory = self.env.get(f"{self.env_prefix}_CREDENTIAL_STORE", "").lower() == "memory"
        return KnownServers(None if memory else self._state_path("known_servers.json"), ask)

    def private_servers(
        self, ask: Callable[[PrivateAddressError], bool] | None = None
    ) -> PrivateServers:
        """Return the servers this program may reach at a private address."""
        memory = self.env.get(f"{self.env_prefix}_CREDENTIAL_STORE", "").lower() == "memory"
        return PrivateServers(None if memory else self._state_path("private_servers.json"), ask)

    def _can_ask(self) -> bool:
        """Whether a person can be asked to accept a server; a JSON error stays parseable."""
        return not self.unattended and _console() and _error_format.get() != "json"

    def _ask_private(self, problem: PrivateAddressError) -> bool:
        """Ask whether to connect to a private server; anything but yes is No."""
        lines = [
            f"{problem.server} has a private address ({', '.join(problem.addresses)}). "
            f"{self.program} asks before it first connects to a server like that."
        ]
        if problem.plaintext:
            lines.append(
                "It uses plain HTTP: anyone on the network between can read what is sent, "
                "credentials included."
            )
        lines.append("If you say yes, it will not ask about this server again.")
        return self._ask_server(lines, "Connect to this server? [y/N]")

    def _private_hint(self, args: argparse.Namespace, error: PrivateAddressError) -> str:
        """Say how a person allows the private server a command was refused for."""
        value, source = self._lasting_allow_private(args)
        if value is not None:
            return f"private servers are ruled out by allow_private ({source}); a person set it"
        if getattr(args, "trust_commands", True) and self.private_servers().path is not None:
            return (
                "for a server on your own network, only if a person agrees: run "
                f"{self.program} trust allow-private {shlex.quote(error.server)}"
            )
        return (
            f"only if a person agrees: {self.env_prefix}_ALLOW_PRIVATE=1 allows private "
            "addresses and plain HTTP on any server"
        )

    def _lasting_allow_private(self, args: argparse.Namespace) -> tuple[Any, str]:
        """Return ``allow_private`` as later commands find it: without this one's flag."""
        settings = self._file_settings(getattr(args, "config", None))
        return self._setting(argparse.Namespace(), settings, "allow_private")

    def _settle_server(
        self, args: argparse.Namespace, options: Mapping[str, Any], url: str
    ) -> cli_auth.Settled:
        """Connect to ``url`` at sign-in, asking what later commands would need answered.

        A sign-in may send nothing itself, and ``--allow-private`` and ``--insecure`` cover
        it alone, so the next command, often an agent's, would be the first to be refused.
        """
        lasting, _ = self._lasting_allow_private(args)
        flagged = bool(options.get("allow_private")) and lasting not in ALLOWING
        servers = options["private_access"]
        if flagged and lasting is None:
            servers = self.private_servers(self._ask_private if self._can_ask() else None)
        settings = self._file_settings(getattr(args, "config", None))
        insecure, source = self._setting(argparse.Namespace(), settings, "insecure")
        client = SafeHttpClient(
            allow_private=lasting in ALLOWING,
            timeout=_connect_timeout(options),
            insecure=insecure is not None and _on_off(insecure, "insecure", source),
            trust=options["trust"],
            private=servers,
        )
        try:
            client.proxy_for(url)
        except ConfigError as error:  # an unusable proxy: only a request needs to report it
            return cli_auth.Settled(problem=str(error))
        todo: list[str] = []
        try:
            try:
                client.reach(url)
            except (PlaintextError, PrivateAddressError) as error:
                private = isinstance(error, PrivateAddressError)
                if isinstance(error, PrivateAddressError):
                    todo.append(
                        f"{error.server} has a private address, which later commands refuse; "
                        + self._private_hint(args, error)
                    )
                if not flagged:
                    raise
                dataclasses.replace(client, allow_private=True).reach(url)
                if not private:  # plain HTTP to an address not known to be private
                    todo.append(f"later commands refuse this server: {error}")
        except UntrustedCertificateError as error:
            todo.append(f"{error}; {self._certificate_hint(args, error)}")
            problem = "" if options.get("insecure") else str(error)
            return cli_auth.Settled("; ".join(todo), problem)
        except TransportError as error:
            return cli_auth.Settled("; ".join(todo), str(error))
        return cli_auth.Settled("; ".join(todo))

    def _ask_certificate(self, problem: UntrustedCertificateError) -> bool:
        """Show an unknown or changed certificate and ask whether to trust it.

        A changed one can mean an interception, so a habitual "y" does not accept it.
        """
        changed = problem.accepted is not None
        if problem.accepted is not None:
            advice = (
                "This is normal if the server's certificate was renewed or replaced, or the "
                "server was set up again. If you know of no such change, someone may be "
                "intercepting the connection: do not accept it."
            )
            lines = [
                f"WARNING: the certificate of {problem.origin} has changed since you accepted it.",
                f"  Accepted SHA-256: {show_fingerprint(problem.accepted)}",
                f"  Now SHA-256:      {show_fingerprint(problem.fingerprint)}",
                advice,
                "To be sure, compare the new fingerprint with the server's own.",
            ]
        else:
            why = f" ({problem.reason})" if problem.reason else ""
            lines = [
                f"The certificate of {problem.origin} is not trusted{why}.",
                f"  SHA-256: {show_fingerprint(problem.fingerprint)}",
                "Compare this fingerprint with the server's own. A proxy that inspects traffic "
                "shows its own certificate here.",
            ]
        if problem.public:
            lines.append(
                "This is a public address, whose certificate should normally be valid: someone "
                "may be intercepting the connection."
            )
        lines.append(
            f"If you accept it, {self.program} will trust the new certificate for "
            f"{problem.origin} in place of the old one."
            if changed
            else f"If you say yes, {self.program} will trust this certificate for "
            f"{problem.origin} and ask again only if it changes."
        )
        if changed:
            return self._ask_server(
                lines,
                'Type "replace" to trust the new certificate, or press Enter to refuse:',
                frozenset({"replace"}),
            )
        return self._ask_server(lines, "Trust this certificate? [y/N]")

    @staticmethod
    def _ask_server(
        lines: Sequence[str], question: str, accepting: frozenset[str] = frozenset({"y", "yes"})
    ) -> bool:
        """Show ``lines`` and ask ``question`` on the terminal; only ``accepting`` counts."""
        text = wrap("\n".join([*lines, question]), sys.stderr)
        sys.stderr.write(f"{text} ")
        sys.stderr.flush()
        # End of input is No.
        return sys.stdin.readline().strip().lower() in accepting

    def _certificate_hint(self, args: argparse.Namespace, error: UntrustedCertificateError) -> str:
        """Say how a person accepts the certificate a command was refused for."""
        path = self.known_servers().path
        if getattr(args, "trust_commands", True) and path is not None:
            # Without the fingerprint: an agent must not accept it by copying this command.
            return (
                "a person can accept it on a terminal: run "
                f"{self.program} trust add {shlex.quote(error.origin)}, which shows the "
                "certificate and asks; a script adds the fingerprint the server itself shows"
            )
        if path is not None:
            entry = json.dumps({"servers": {error.origin: {"sha256": error.fingerprint}}})
            how = f"put {entry} in {path}, next to any servers already there"
        else:
            how = "run the command on a terminal (accepted certificates are not saved)"
        return f"only if a person confirms that the server itself shows this fingerprint: {how}"

    def _certificate_error(
        self, args: argparse.Namespace, error: UntrustedCertificateError, err: TextIO
    ) -> int:
        """Report a refused certificate."""
        details = None
        if _error_format.get() == "json":
            details = {
                "server": error.origin,
                "fingerprint": show_fingerprint(error.fingerprint),
                "accepted": show_fingerprint(error.accepted) if error.accepted else None,
            }
        hint = self._certificate_hint(args, error)
        return emit_error(
            self.program, "certificate", str(error), EXIT_TRANSPORT, err, hint=hint, details=details
        )

    def _warn_insecure(self, args: argparse.Namespace, err: TextIO) -> None:
        """Say once per run that certificates are not validated."""
        if getattr(args, "insecure_announced", False):
            return
        args.insecure_announced = True
        message = "certificate validation is off: anyone on the network path can pose as the server"
        if _error_format.get() == "json":
            body = {"type": "certificate", "message": message}
            print(json.dumps({"warning": body}), file=err)
        else:
            print(f"{self.program}: warning: {message}", file=err)

    def profile(self, args: argparse.Namespace, file_settings: dict[str, Any]) -> tuple[str, str]:
        """Return the profile in effect and where it came from.

        A profile named explicitly must exist, except for ``auth login``, which creates it.
        """
        index = self.profiles()
        name, source = self._setting(args, file_settings, "profile")
        if name is None:
            return index.default, "profiles default" if index.names else "default"
        name = check_profile_name(str(name))
        if not index.known(name) and getattr(args, "auth_action", None) != "login":
            raise index.unknown(name)
        return name, source

    def credential_store(self, profile: str | None = None, site: str | None = None) -> TokenStore:
        """Return where ``auth login`` saves secrets for ``profile`` (default: the default).

        The OS keyring or a 0600 file, with keys scoped to the profile; with a ``site``
        (``""``: none configured), only records saved for that site load.
        """
        index = self.profiles()
        inner = default_store(self.program, self.env, self.env_prefix, self.previous_programs)
        return ProfileStore(inner, profile or index.default, on_save=index.add, site=site)

    @staticmethod
    def _auth_http(options: Mapping[str, Any]) -> SafeHttpClient:
        """Return the transport for token endpoints, honouring the client settings."""
        return SafeHttpClient(
            allow_private=bool(options.get("allow_private")),
            timeout=float(options.get("timeout") or 30.0),
            insecure=bool(options.get("insecure")),
            trust=options.get("trust"),
            private=options.get("private_access"),
        )

    def credentials(
        self,
        options: Mapping[str, Any],
        file_settings: Mapping[str, Any],
        plugin: str = "",
        profile: str | None = None,
        usernames: Mapping[str, str] | None = None,
    ) -> ChainAuth:
        """Build the credential chain: plugin, env, command, OAuth client, saved login.

        ``usernames`` are the profile's per-scheme usernames (pre-filled on browser
        sign-in pages). On a terminal, a basic login saved without its password asks for
        it when a request needs it.
        """
        configured: dict[str, Mapping[str, Any]] = dict(self.auth_config or {})
        file_auth = file_settings.get("auth") or {}
        if not isinstance(file_auth, Mapping):
            raise CodapactError("settings 'auth' must map scheme names to OAuth settings")
        for name, value in file_auth.items():
            if not isinstance(value, Mapping):
                raise CodapactError(f"settings auth.{name} must be a mapping")
            configured[str(name)] = {**configured.get(str(name), {}), **value}
        if self.model is None and plugin:
            raise CodapactError("auth plugins need the generated model; regenerate the CLI")
        api = self.model() if self.model is not None else Api(self.api_name, "", ())
        contract = api.servers[0].url if api.servers else ""
        transport = str(options.get("base_url") or contract or "")
        return build_cli_auth(
            api,
            program=self.program,
            prefix=self.env_prefix,
            environ=self.env,
            store=self.credential_store(profile, transport),  # bound to where requests go
            http=self._auth_http(options),
            plugin=plugin or None,
            configured=configured,
            base_url=transport,
            usernames=usernames,
            ask=self.secret_prompt if _interactive() and not self.unattended else None,
        )

    def settings(self, args: argparse.Namespace) -> dict[str, Any]:
        """Resolve client options: flags, then environment, then the settings file."""
        options = self.resolve(args)[0]
        for own in ("trust", "private_access"):  # for the CLI's transports: no client takes them
            options.pop(own, None)
        return options

    def output_format(self, args: argparse.Namespace, default: str = "json") -> str:
        """Return the output format: flag, environment, settings file, then ``default``."""
        try:
            file_settings = self._file_settings(getattr(args, "config", None))
        except CodapactError:
            file_settings = {}
        value, _ = self._setting(args, file_settings, "output")
        if value is None:
            return default
        if value not in OUTPUT_FORMATS:
            raise CodapactError(f"output format must be one of {', '.join(OUTPUT_FORMATS)}")
        return str(value)

    def compact_json(self, args: argparse.Namespace, out: TextIO) -> bool:
        """Whether JSON output is compact: ``<PREFIX>_JSON_STYLE``, then the settings file.

        ``auto`` (the default) indents for a terminal and prints compact JSON to a pipe or
        file, where an agent or script reads it and indentation only adds tokens and bytes.
        """
        try:
            file_settings = self._file_settings(getattr(args, "config", None))
        except CodapactError:
            file_settings = {}
        value, _ = self._setting(args, file_settings, "json_style")
        style = str(value or "auto").lower()
        if style not in JSON_STYLES:
            raise CodapactError(f"json style must be one of {', '.join(JSON_STYLES)}")
        if style == "auto":
            isatty = getattr(out, "isatty", None)
            return not (callable(isatty) and isatty())
        return style == "compact"

    def _config_path(self, explicit: str | None) -> Path:
        if explicit:
            return Path(explicit)
        return self._state_path("config.json")

    def _state_path(self, name: str) -> Path:
        """``$XDG_CONFIG_HOME/<program>/<name>``, or a previous name's copy when only it exists."""
        root = Path(self.env.get("XDG_CONFIG_HOME") or str(Path.home() / ".config"))
        current = root / self.program / name
        if current.exists():
            return current
        for old in self.previous_programs:
            if (root / old / name).is_file():
                return root / old / name
        return current

    def _file_settings(self, explicit: str | None) -> dict[str, Any]:
        path = self._config_path(explicit)
        if not explicit and not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            raise CodapactError(f"cannot read settings file {path}") from None
        if not isinstance(data, dict) or set(data) - SETTINGS_KEYS:
            raise CodapactError(f"{path}: allowed keys are {', '.join(sorted(SETTINGS_KEYS))}")
        if not isinstance(data.get("defaults", {}), dict):
            raise CodapactError(f"{path}: 'defaults' must map option names to values")
        return data

    def _config_check(self, explicit: str | None) -> cli_tools.Check:
        path = self._config_path(explicit)
        if not explicit and not path.is_file():
            return cli_tools.Check("settings file", "info", f"none (optional): {path}")
        try:
            data = self._file_settings(explicit)
        except CodapactError as error:
            return cli_tools.Check("settings file", "fail", str(error))
        keys = ", ".join(sorted(data)) or "empty"
        return cli_tools.Check("settings file", "ok", f"{path} ({keys})")

    def _pre_scan(
        self, argv: Sequence[str], parser: argparse.ArgumentParser | None = None
    ) -> argparse.Namespace:
        """Find ``--config``, ``--error-format`` and ``--persona`` without failing.

        With ``parser``, they are read the way argparse reads them, so an API parameter
        that takes ``--config`` on its own command is not the settings file. Without
        one (before the parser exists), a plain scan is the best guess.
        """
        found: dict[str, str | None] = {"config": None, "error_format": None, "persona": None}
        if parser is not None:
            return argparse.Namespace(
                **{
                    key: cli_tools.option_value(parser, argv, "--" + key.replace("_", "-"))
                    for key in found
                }
            )
        words = list(argv)
        for index, word in enumerate(words):
            if word == "--":
                break
            name, eq, value = word.partition("=")
            for key in found:
                flag = "--" + key.replace("_", "-")
                # argparse also takes an abbreviation such as --pers for --persona.
                if name != flag and not (key == "persona" and _abbreviates(name, flag)):
                    continue
                if eq:
                    found[key] = value
                elif index + 1 < len(words):
                    found[key] = words[index + 1]
        return argparse.Namespace(**found)

    def parse(
        self, parser: argparse.ArgumentParser, argv: Sequence[str] | None = None
    ) -> argparse.Namespace:
        """Parse ``argv``; settings-file ``defaults`` satisfy otherwise required options.

        A settings file that cannot be read is ignored here and reported by ``run``.
        """
        words = list(sys.argv[1:] if argv is None else argv)
        known = self._pre_scan(words, parser)
        try:
            file_settings = self._file_settings(known.config)
        except CodapactError:
            file_settings = {}
        state = _parse_state.set((parser, tuple(words)))
        mode = _error_format.set(self._error_mode(known.error_format, file_settings))
        try:
            defaults = file_settings.get("defaults", {})
            dests = {"p_" + str(key).replace("-", "_") for key in defaults}
            supplied: list[argparse.Action | argparse._MutuallyExclusiveGroup] = [
                action for action in _actions(parser) if action.required and action.dest in dests
            ]
            supplied += [  # a nullable option and its --clear-NAME
                group
                for group in _exclusive_groups(parser)
                if group.required and any(a.dest in dests for a in group._group_actions)
            ]
            for item in supplied:
                item.required = False
            args, extras = parser.parse_known_args(words)
            args.supplied = supplied
            command = selected(parser, args)
            if extras:
                _name_guarded_switches(parser, words)
                # Report leftovers against the command they were given to, not the root.
                command.error(f"unrecognized arguments: {' '.join(extras)}")
            return args
        finally:
            _error_format.reset(mode)
            _parse_state.reset(state)

    def _error_mode(self, flag: str | None, file_settings: dict[str, Any] | None = None) -> str:
        """Return the error format: flag, environment, settings file, then ``text``."""
        if file_settings is None:
            try:
                file_settings = self._file_settings(None)
            except CodapactError:
                file_settings = {}
        value = (
            flag
            or self.env.get(f"{self.env_prefix}_ERROR_FORMAT")
            or file_settings.get("error_format")
        )
        return str(value) if value in ERROR_FORMATS else "text"

    def _args_error_mode(self, args: argparse.Namespace) -> str:
        try:
            file_settings = self._file_settings(getattr(args, "config", None))
        except CodapactError:
            file_settings = {}
        return self._error_mode(getattr(args, "error_format", None), file_settings)

    def apply_defaults(self, args: argparse.Namespace) -> None:
        """Fill options the user omitted from the settings file's ``defaults``.

        Keys are option names without dashes (``plan_id`` or ``plan-id``).
        """
        defaults = self._file_settings(getattr(args, "config", None)).get("defaults", {})
        # Positional arguments leave no attribute when omitted, so also accept every
        # option the command declares (``flags`` maps sources to ``--option`` names).
        declared = {
            "p_" + flag.removeprefix("--").replace("-", "_")
            for flag in (getattr(args, "flags", None) or {}).values()
        }
        for key, value in defaults.items():
            dest = "p_" + str(key).replace("-", "_")
            if (hasattr(args, dest) or dest in declared) and getattr(args, dest, None) is None:
                setattr(args, dest, value)

    # ------------------------------------------------------------ personas

    def active_personas(
        self, words: Sequence[str] = (), parser: argparse.ArgumentParser | None = None
    ) -> tuple[list[str], str]:
        """Return the active persona names and where they were chosen.

        ``--persona`` wins, then ``<PREFIX>_PERSONA``, the settings file's ``persona``,
        and ``cli.default_persona``; with none of them every command shows. With
        ``parser``, ``--persona`` is found the way argparse finds it.
        """
        if not self.personas:
            return [ALL_PERSONAS], "none defined"
        known = self._pre_scan(words)
        if parser is not None:
            known.persona = cli_tools.option_value(parser, words, "--persona")
            known.config = cli_tools.option_value(parser, words, "--config")
        try:
            file_settings = self._file_settings(known.config)
        except CodapactError:
            file_settings = {}
        for value, where in (
            (known.persona, "--persona"),
            (self.env.get(f"{self.env_prefix}_PERSONA"), f"{self.env_prefix}_PERSONA"),
            (file_settings.get("persona"), "settings file"),
            (self.default_persona, "default"),
        ):
            if value:
                names = [n.strip() for n in str(value).split(",") if n.strip()]
                unknown = [n for n in names if n != ALL_PERSONAS and n not in self.personas]
                if unknown:
                    choices = ", ".join([*self.personas, ALL_PERSONAS])
                    # Only a flag's value is echoed: an environment variable or settings
                    # entry may hold something else by mistake, a credential included.
                    named = f" {', '.join(unknown)}" if where == "--persona" else ""
                    raise CodapactError(
                        f"unknown persona{named} (from {where}); choose from "
                        f"{choices}, or run {self.program} personas"
                    )
                if names:
                    return names, where
        return [ALL_PERSONAS], "default"

    def _apply_persona(self, parser: argparse.ArgumentParser, words: Sequence[str]) -> None:
        """Hide commands outside the active personas and say so at the end of root help."""
        if not self.personas:
            return
        names, _ = self.active_personas(words, parser)
        if ALL_PERSONAS in names:
            return
        operations = {str(op) for name in names for op in self.personas[name].get("operations", ())}
        shown, total = cli_tools.apply_persona(parser, operations)
        lead = f"  {self.program} "
        parser.epilog = "\n".join(
            line
            for line in (parser.epilog or "").split("\n")
            if not (
                line.startswith(lead) and cli_tools.is_hidden(parser, line[len(lead) :].split())
            )
        )
        note = (
            f"persona: {','.join(names)} ({shown} of {total} commands shown). Hidden commands "
            f"still run. --persona {ALL_PERSONAS} shows every command; {self.program} personas "
            "lists the others."
        )
        parser.epilog = f"{note}\n\n{parser.epilog}" if parser.epilog else note

    def persona_summary(
        self, words: Sequence[str] = (), parser: argparse.ArgumentParser | None = None
    ) -> dict[str, Any]:
        """The personas and which are active, for ``personas`` and ``describe``."""
        names, where = self.active_personas(words, parser)
        return {
            "active": names,
            "chosen_by": where,
            "available": [
                {
                    "name": name,
                    "description": str(spec.get("description", "")),
                    "commands": len(spec.get("operations", ())),
                    "active": name in names or ALL_PERSONAS in names,
                }
                for name, spec in (self.personas or {}).items()
            ],
            "usage": (
                f"--persona NAME[,NAME] or {self.env_prefix}_PERSONA picks personas; "
                f"{ALL_PERSONAS} shows every command. Commands outside them still run."
            ),
        }

    # ------------------------------------------------------------ execution

    def _report_mismatches(self, caught: list[warnings.WarningMessage], err: TextIO) -> None:
        if _error_format.get() == "json":
            for w in caught:
                if issubclass(w.category, ResponseValidationWarning):
                    body = {"type": "contract", "message": str(w.message)}
                    print(json.dumps({"warning": body}, ensure_ascii=False), file=err)
        else:
            for line in _mismatch_lines(self.program, caught):
                print(line, file=err)
        for w in caught:
            if not issubclass(w.category, ResponseValidationWarning):
                warnings.warn_explicit(w.message, w.category, w.filename, w.lineno)

    def main(
        self,
        build_parser: Callable[[], argparse.ArgumentParser],
        make_client: Callable[[dict[str, Any]], Any],
        load_model: Callable[[], Api],
        argv: Sequence[str] | None = None,
        *,
        stdout: TextIO | None = None,
        stderr: TextIO | None = None,
    ) -> int:
        """Parse ``argv`` and run one generated or built-in command; return the exit code."""
        words = list(sys.argv[1:] if argv is None else argv)
        out = stdout or _utf8(sys.stdout)
        err = stderr or _utf8(sys.stderr)
        token = _error_format.set(self._error_mode(self._pre_scan(words).error_format))
        try:
            try:
                with contextlib.redirect_stdout(err):  # output is data; an extension may print
                    parser = build_parser()
            except ConfigError as error:  # a cli.extensions module that will not load
                return emit_error(self.program, "usage", str(error), EXIT_USAGE, err)
            # Now --error-format can be told apart from an API parameter of that name.
            _error_format.set(self._error_mode(self._pre_scan(words, parser).error_format))
            try:
                self._apply_persona(parser, words)
            except CodapactError as error:
                return emit_error(self.program, "usage", str(error), EXIT_USAGE, err)
            if words[:1] == ["__complete"]:
                for candidate in cli_tools.complete(parser, words[1:]):
                    print(candidate, file=out)
                return EXIT_OK
            args = self.parse(parser, words)
            args.command_words = " ".join(selected(parser, args).prog.split()[1:])
            args.argv_words = tuple(words)
            args.trust_commands = _has_trust_commands(parser)
            builtin = getattr(args, "builtin", None)
            if builtin == "mcp":
                return self._mcp(args, parser, make_client, load_model, out, err)
            if builtin is not None:
                return self._builtin(builtin, args, parser, load_model, out, err)
            return self.run(args, make_client, args.handler, stdout=out, stderr=err)
        except KeyboardInterrupt:
            return emit_error(self.program, "interrupted", "interrupted", EXIT_INTERRUPTED, err)
        finally:
            _error_format.reset(token)

    def _builtin(
        self,
        name: str,
        args: argparse.Namespace,
        parser: argparse.ArgumentParser,
        load_model: Callable[[], Api],
        out: TextIO,
        err: TextIO,
    ) -> int:
        token = _error_format.set(self._args_error_mode(args))
        try:
            try:
                self._guard_saved_state(name, args)
                if getattr(args, SAVE_DEST, None) is not None:
                    raise CodapactError(f"--save does not apply to {name}")
            except CodapactError as error:
                return emit_error(self.program, "usage", str(error), EXIT_USAGE, err)
            if name == "completion":
                out.write(cli_tools.completion_script(self.program, args.shell))
                return EXIT_OK
            if name == "skill":
                return self._skill(args, out, err)
            fmt = self.output_format(args)
            if name == "trust":
                return self._trust(args, fmt, out)
            if name == "personas":
                summary = self.persona_summary(getattr(args, "argv_words", ()), parser)
                if fmt == "table":
                    render(summary["available"], fmt, out)
                    out.write(f"\nactive: {','.join(summary['active'])}\n{summary['usage']}\n")
                else:
                    render(summary, fmt, out, compact=self.compact_json(args, out))
                return EXIT_OK
            if name == "auth":
                return self._auth(args, load_model(), fmt, out, err)
            if name == "describe":
                api = load_model()
                grouped = (
                    getattr(args, "brief", False)
                    and not args.words
                    and sum(1 for _ in cli_tools.leaves(parser)) > cli_tools.BRIEF_GROUP_LIMIT
                )
                header = {
                    "program": self.program,
                    "version": self.program_version,
                    "api": {"name": self.api_name, "version": self.api_version},
                    "usage": f"{self.program} [global options] COMMAND [arguments]",
                    "global_options": _global_options(parser),
                    "environment": self._environment(api),
                    "exit_codes": {str(k): v for k, v in EXIT_CODES.items()},
                    "start": self._start_steps(api, grouped=grouped),
                    "notes": [
                        (
                            f"{self.program} describe COMMAND [COMMAND ...] adds JSON argument "
                            "schemas and pick_keys, the keys --pick takes; --schemas adds the "
                            "output JSON Schema."
                        ),
                        "Commands with the read_only trait only read; others change data.",
                        (
                            "Results print to stdout as JSON unless --output says otherwise; "
                            "the JSON is compact unless stdout is a terminal."
                        ),
                        "Errors print to stderr; --error-format json makes them one JSON object.",
                        "JSON arguments accept inline JSON, @file, or @- for stdin.",
                        "--dry-run prints the HTTP request without sending it.",
                        *(
                            [
                                "Commands with returns_file return bytes, such as an image: "
                                + (
                                    "--save FILE downloads them to a new file. Without it, "
                                    if self.saves_files()
                                    else "-o raw prints them as they are. Without it, "
                                )
                                + "bytes that are not text are an error."
                            ]
                            if any(returns_bytes(api, op) for op in api.operations)
                            else []
                        ),
                        (
                            "A command's shadowed_globals lists global options whose flag "
                            "is one of its API parameters; give those before the command name."
                        ),
                        *(
                            [
                                f"{self.program} skill install --dir DIR installs this CLI's "
                                "agent skill into a skills directory; skill show prints it."
                            ]
                            if self.skill
                            else []
                        ),
                        *(
                            note
                            for extension in self.loaded_extensions()
                            if extension_method(extension, "notes") is not None
                            for note in extension.notes() or ()
                        ),
                    ],
                }
                if api.auth_schemes:
                    header["auth"] = self._auth_summary(api)
                if self.personas:
                    header["personas"] = self.persona_summary(
                        getattr(args, "argv_words", ()), parser
                    )
                if getattr(args, "brief", False):
                    keep = (
                        "program",
                        "version",
                        "api",
                        "usage",
                        "personas",
                        "start",
                        "auth",
                        "exit_codes",
                    )
                    header = {k: header[k] for k in (*keep, "notes") if k in header}
                result = cli_tools.describe(
                    parser,
                    args.words,
                    header,
                    api=api,
                    brief=getattr(args, "brief", False),
                    schemas=getattr(args, "schemas", False),
                )
                render(
                    result,
                    fmt if fmt != "table" else "json",
                    out,
                    compact=self.compact_json(args, out),
                )
                return EXIT_OK
            resolved: list[tuple[dict[str, Any], dict[str, str]]] = []

            def settings() -> tuple[dict[str, Any], dict[str, str]]:
                # Resolved once: the login probe reuses the credential chain doctor inspected,
                # so a password-manager command runs (and prompts) only once.
                if not resolved:
                    resolved.append(self.resolve(args, err))
                return resolved[0]

            checks = self._doctor(args, load_model, settings).run(offline=args.offline)
            rows = [c.as_dict() for c in checks]
            fmt = self.output_format(args, "table" if out.isatty() else "json")
            if fmt == "table":
                # Table cells are cut short; each fix is printed in full below the table.
                render([{k: v for k, v in r.items() if k != "fix"} for r in rows], fmt, out)
                for check in checks:
                    if check.fix:
                        out.write(f"\n{check.check}: {check.fix}\n")
            else:
                render(rows, fmt, out, compact=self.compact_json(args, out))
            return cli_tools.doctor_exit_code(checks)
        except UntrustedCertificateError as error:
            return self._certificate_error(args, error, err)
        except TransportError as error:
            return self.failure(error, args).emit(self.program, err)
        except CodapactError as error:
            return emit_error(self.program, "usage", str(error), EXIT_USAGE, err)
        finally:
            _error_format.reset(token)

    def _doctor(
        self,
        args: argparse.Namespace,
        load_model: Callable[[], Api],
        settings: Callable[[], tuple[dict[str, Any], dict[str, str]]],
    ) -> cli_tools.Doctor:
        return cli_tools.Doctor(
            program=self.program,
            version=self.program_version,
            env_prefix=self.env_prefix,
            env=self.env,
            load_model=load_model,
            settings=settings,
            dry_run=bool(getattr(args, "dry_run", False)),
            server_fix=lambda error: (
                self._private_hint(args, error)
                if isinstance(error, PrivateAddressError)
                else self._certificate_hint(args, error)
            ),
            config_status=lambda: self._config_check(getattr(args, "config", None)),
            sessions={
                name: str(spec["check"]) if spec["check"] else None
                for name, spec in (self.auth_config or {}).items()
                if "check" in spec
            },
            call=lambda operation, scheme: self._probe(
                args, load_model(), operation, scheme, resolved=settings()[0]
            ),
        )

    def _mcp(
        self,
        args: argparse.Namespace,
        parser: argparse.ArgumentParser,
        make_client: Callable[[dict[str, Any]], Any],
        load_model: Callable[[], Api],
        out: TextIO,
        err: TextIO,
    ) -> int:
        """Print client setup, or serve this CLI's commands as MCP tools until stdin closes."""
        try:
            mcp_tools.refuse_output_options(args)
            default = str((self.mcp or {}).get("access") or "read")
            access = mcp_tools.allowed_access(
                args.mcp_access, default, self._switch(args, "read_only")
            )
            if args.mcp_action == "config":
                words = (
                    [] if args.mcp_access is None and access == default else ["--access", access]
                )
                out.write(
                    mcp_tools.client_config(
                        self.program,
                        self.distribution,
                        args.mcp_client,
                        args.mcp_tools,
                        words,
                        mcp_tools.passed_on(parser, args),
                    )
                )
                return EXIT_OK
            try:
                from codapact.runtime import mcp_server  # noqa: PLC0415 - needs the mcp extra
            except ImportError as error:
                raise CodapactError(
                    f"mcp serve needs the mcp extra ({error.name} is missing): "
                    f"{mcp_tools.launch_line(self.program, self.distribution)} mcp serve"
                ) from None
            mcp_server.serve(
                dataclasses.replace(self, unattended=True),
                args,
                parser,
                make_client,
                load_model(),
                access,
                err,
            )
        except CodapactError as error:
            return emit_error(self.program, "usage", str(error), EXIT_USAGE, err)
        return EXIT_OK

    def _auth(self, args: argparse.Namespace, api: Api, fmt: str, out: TextIO, err: TextIO) -> int:
        options, sources = self.resolve(args, err)
        chain = options["auth"]
        file_settings = self._file_settings(getattr(args, "config", None))
        profile, _ = self.profile(args, file_settings)
        interactive = _interactive()
        contract = api.servers[0].url if api.servers else ""
        commands = cli_auth.AuthCommands(
            program=self.program,
            prefix=self.env_prefix,
            api=api,
            chain=chain,
            store=self.credential_store(profile, str(options.get("base_url") or contract)),
            profiles=self.profiles(),
            http=self._auth_http(options),
            environ=self.env,
            configured=self.auth_config or {},
            err=err,
            prompt=self.prompt if interactive else input,
            secret_prompt=self.secret_prompt,
            interactive=interactive,
            contract_url=contract,
            base_url_source=sources.get("base_url", ""),
            fallback_base_url=str(file_settings.get("base_url") or contract),
            base_url=str(options.get("base_url") or contract),
            settle_server=partial(self._settle_server, args, options),
            show_steps=_error_format.get() != "json",  # a JSON error stays parseable
        )
        try:
            if args.auth_action == "token":
                # Printing the credential is this command's purpose (`$(prog auth token)`).
                out.write(commands.secret(args) + "\n")
                return 0
            result = commands.run(args)
            found = None
            if args.auth_action == "login":
                found = self._check_login(args, api, commands, result, err)
        except AuthError as error:
            return emit_error(self.program, "auth", str(error), EXIT_AUTH, err)
        if args.auth_action == "login":
            if found is not None and found.status == "fail" and found.code is None:
                message = f"the login is saved, but it does not work: {found.detail}"
                return emit_error(
                    self.program, "auth", message, EXIT_AUTH, err, hint=found.fix or None
                )
            if found is not None:
                result["verified"] = found.status == "ok"
                result["check"] = found.detail
            notes = [
                str(result.get("note", "")),
                self._overriding(commands.scheme(result["scheme"]), result, file_settings),
                found.fix if found is not None else "",
            ]
            if any(notes):
                result["note"] = "; ".join(filter(None, notes))
        compact = self.compact_json(args, out)
        if args.auth_action == "status":
            fmt = self.output_format(args, "table" if out.isatty() else "json")
            render(result, fmt, out, compact=compact)
        else:
            render(result, fmt if fmt != "table" else "json", out, compact=compact)
        return EXIT_OK

    def _check_login(
        self,
        args: argparse.Namespace,
        api: Api,
        commands: cli_auth.AuthCommands,
        saved: Mapping[str, Any],
        err: TextIO,
    ) -> cli_tools.Check | None:
        """Make one read-only call with the login just saved, and with no other credential.

        ``saved`` is what ``login`` reported. Nothing else that could supply a credential
        is consulted: it may be a command that asks a person, and it proves nothing about
        this login. ``None`` for a browser sign-in: the site's own page has accepted it.
        """
        name = str(saved["scheme"])
        scheme = commands.scheme(name)
        if commands.uses_browser(scheme):
            return None
        args = argparse.Namespace(**vars(args))
        args.profile = commands.profile or None  # --new has just named it
        options, sources = self.resolve(args, err)
        providers: tuple[AuthProvider, ...] = options["auth"].providers
        fields = field_specs((self.auth_config or {}).get(name))
        given = [field_variable(self.env_prefix, name, field) for field in fields]
        reason = commands.unreachable(str(options.get("base_url") or commands.contract_url))
        if getattr(args, "dry_run", False):
            reason = "--dry-run"
        elif self.profiles().path is None:
            reason = f"{self.env_prefix}_CREDENTIAL_STORE=memory keeps no login"
        elif "password" in saved:
            reason = "the password is asked when a command needs it"
        elif fields and isinstance(providers[0], EnvAuth):
            reason = f"no auth plugin uses these fields; set {self.env_prefix}_AUTH_PLUGIN"
        elif overriding := [variable for variable in given if self.env.get(variable)]:
            reason = f"{', '.join(overriding)} in the environment overrides it"
        elif fields and providers[0].credential(scheme) is None:
            reason = f"the auth plugin does not sign in to {name}"
        # Declared fields are for the plugin, which comes first; any other login is itself one.
        options["auth"] = ChainAuth(providers[:1] if fields else providers[-1:])
        record = commands.store.load(name) or {}
        if record.get("type") == "oauth2":  # just issued: used as it is, never refreshed
            options["auth"] = StaticAuth({name: str(record.get("access_token"))})
        doctor = self._doctor(args, lambda: api, lambda: (options, sources))
        skipped = f"not checked: {reason}" if reason else None
        return doctor.check_login(api, name, "saved login", commands.profile_name, skipped)

    def _overriding(
        self, scheme: AuthScheme, saved: Mapping[str, Any], file_settings: Mapping[str, Any]
    ) -> str:
        """Say which setting commands take the credential from instead of a saved login.

        It follows the order of the credential chain, and only looks: a command is not run.
        """
        base = env_variable(self.env_prefix, scheme.name)
        source = ""
        if EnvAuth(self.env_prefix, self.env).credential(scheme) is not None:
            basic = scheme.kind is AuthKind.BASIC
            source = f"{base}_USERNAME and {base}_PASSWORD" if basic else base
        elif scheme.kind is not AuthKind.CUSTOM and self.env.get(f"{base}_COMMAND", "").strip():
            source = f"{base}_COMMAND"
        elif scheme.kind is AuthKind.OAUTH2 and saved.get("flow") != "ClientCredentials":
            configured = {
                **((self.auth_config or {}).get(scheme.name) or {}),
                **((file_settings.get("auth") or {}).get(scheme.name) or {}),
            }
            client = scheme_settings(scheme, self.env_prefix, self.env, configured)
            interactive = client.flow in ("device_code", "authorization_code")
            if client.client_id and client.client_secret and not interactive:
                source = "the configured OAuth client credentials"
        return f"commands use {source} instead of this login" if source else ""

    def _start_steps(self, api: Api, *, grouped: bool = False) -> list[str]:
        """Return the steps an agent or script follows to start using this CLI."""
        p = self.program
        steps = [
            f"Run {p} doctor once per session; it makes one signed-in call (the login row). "
            "Exit 0 means ready; 3 means credentials are missing or rejected; 4 means the API "
            "is unreachable; 1 means another check failed. Each row's detail says how to fix it.",
        ]
        if api.auth_schemes:
            steps.append(
                "Credentials come from a person: never invent one. auth lists where each is "
                f"read from. {p} auth status shows what is configured; "
                f"{p} auth profiles lists saved accounts (choose one with --profile NAME)."
            )
        if self.personas:
            steps.append(
                f"Pick the personas that fit the task ({p} personas lists them) and pass "
                f"--persona NAME[,NAME] or set {self.env_prefix}_PERSONA; describe and help "
                f"then show only their commands. --persona {ALL_PERSONAS} shows everything."
            )
        steps += [
            (
                f"{p} describe --brief lists command groups; find a command with "
                f"{p} describe GROUP --brief"
                if grouped
                else f"Find a command with {p} describe --brief"
            )
            + ", then read the arguments of every command the task needs in one call: "
            f"{p} describe COMMAND [COMMAND ...] (a group names all its commands; add --schemas "
            f"for output JSON Schemas). {p} COMMAND --help shows the arguments with examples.",
            "Ask only for what the task needs, from the first call: a whole list can be very "
            "large. --pick KEYS keeps those keys (describe COMMAND lists them under pick_keys), "
            "and the API's own filter arguments (fields, limits) shrink the response at the "
            "source."
            + (" --slim drops boilerplate fields." if self.slim else "")
            + " JSON piped to a program is compact by default; on commands with the paginated "
            "trait, --all with -o jsonl streams every page one item per line.",
            f"When the task only reads, put --read-only before the command name ({p} "
            "--read-only COMMAND): commands that change data are then refused. Pass --dry-run "
            "to see the HTTP request a command would send without sending it.",
        ]
        return steps

    def _auth_summary(self, api: Api) -> dict[str, Any]:
        """Describe each credential scheme: where it is read from and how to save one."""
        p = self.program
        env = EnvAuth(self.env_prefix, {})
        many = len(api.auth_schemes) > 1
        schemes = []
        for scheme in api.auth_schemes:
            variable = env.variable(scheme)
            login = f"{p} auth login" + (f" --scheme {scheme.name}" if many else "")
            settings = (self.auth_config or {}).get(scheme.name) or {}
            fields = field_specs(settings)
            entry: dict[str, Any] = {"scheme": scheme.name, "kind": scheme.kind.value}
            docs = settings.get("docs") or scheme.docs
            if docs:
                entry["docs"] = docs
            browser = settings.get("browser") is not None and not fields  # fields win
            if fields:
                entry["environment"] = [env_variable(variable, name) for name in fields]
                entry["login"] = login
            elif scheme.kind is AuthKind.CUSTOM:
                if browser:
                    entry["login"] = login
                elif not self.auth_plugin:
                    entry["environment"] = [f"{self.env_prefix}_AUTH_PLUGIN"]
            elif scheme.kind is AuthKind.BASIC:
                entry["environment"] = [f"{variable}_USERNAME", f"{variable}_PASSWORD"]
                entry["login"] = login
                keeps = settings.get("save_secret")
                opt_in = " --save-secret" if keeps is False else ""
                entry["login_stdin"] = f"{login} --username USER --with-token{opt_in}"
            else:
                entry["environment"] = [variable, f"{variable}_COMMAND"]
                entry["login"] = login
                entry["login_stdin"] = f"{login} --with-token"
                if scheme.kind is AuthKind.OAUTH2 and (scheme.flows or scheme.discovery_url):
                    flows = sorted({f.kind.value for f in scheme.flows})
                    if flows:
                        entry["flows"] = flows
            if browser:
                entry["sign_in"] = "browser"
            schemes.append(entry)
        summary: dict[str, Any] = {}
        required = cli_tools.auth_required(api)
        if required:
            summary["required_for"] = required
        summary["schemes"] = schemes
        summary["note"] = (
            f"{p} auth login prompts without echo (or runs an OAuth or browser sign-in) and saves "
            "to the OS keyring; a person runs it in their own terminal. login_stdin reads the "
            "secret from stdin. Environment variables take precedence over saved logins."
        )
        return summary

    def _environment(self, api: Api) -> dict[str, str]:
        e = self.env_prefix
        found = {
            f"{e}_BASE_URL": "API base URL",
            f"{e}_TIMEOUT": "request timeout in seconds",
            f"{e}_ALLOW_PRIVATE": "1 allows plain HTTP and private hosts",
            f"{e}_INSECURE": "1 skips certificate validation (local, high-trust networks only)",
            f"{e}_RESPONSE_VALIDATION": "strict, warn, or off",
            f"{e}_OUTPUT": "default output format",
            f"{e}_JSON_STYLE": "auto (indent on a terminal), pretty, or compact",
            f"{e}_ERROR_FORMAT": "text or json",
            f"{e}_READ_ONLY": "1 refuses every command that changes data",
        }
        if self.slim:
            found[f"{e}_SLIM"] = f"1 drops {', '.join(self.slim)} from results"
        if self.personas:
            found[f"{e}_PERSONA"] = (
                f"personas whose commands show (comma-separated; {ALL_PERSONAS}: every command)"
            )
        auth = EnvAuth(e, {})
        if api.auth_schemes:
            found[f"{e}_AUTH_PLUGIN"] = "package.module:factory returning an AuthProvider"
            found[f"{e}_CREDENTIAL_STORE"] = "where auth login saves: keyring, file, or memory"
            found[f"{e}_PROFILE"] = "saved-login profile to use (see auth profiles)"
        configured = self.auth_config or {}
        if any(
            (configured.get(s.name) or {}).get("browser") is not None
            and not field_specs(configured.get(s.name))
            for s in api.auth_schemes
        ):
            found[f"{e}_BROWSER"] = "browser for auth login's sign-in: chrome, msedge or chromium"
            found[f"{e}_SIGNIN_FLOW"] = "file with recorded sign-in steps for auth login"
        for scheme in api.auth_schemes:
            variable = auth.variable(scheme)
            for name, spec in field_specs(configured.get(scheme.name)).items():
                kind = "secret field" if spec.get("secret") else "field"
                help_text = f": {spec['help']}" if spec.get("help") else ""
                found[env_variable(variable, name)] = f"{scheme.name} {kind} {name}{help_text}"
            if scheme.kind is AuthKind.CUSTOM:
                continue
            if scheme.kind is AuthKind.BASIC:
                found[f"{variable}_USERNAME"] = f"username for {scheme.name}"
                found[f"{variable}_PASSWORD"] = f"password for {scheme.name}"
            else:
                found[variable] = f"credential for {scheme.name} ({scheme.kind.value})"
            found[f"{variable}_COMMAND"] = f"command printing the {scheme.name} credential"
            if scheme.kind is AuthKind.OAUTH2:
                found[f"{variable}_CLIENT_ID"] = f"OAuth client id for {scheme.name}"
                found[f"{variable}_CLIENT_SECRET"] = (
                    f"OAuth client secret for {scheme.name} (client credentials)"
                )
                found[f"{variable}_SCOPES"] = f"OAuth scopes for {scheme.name}"
        return found

    def _probe(
        self,
        args: argparse.Namespace,
        api: Api,
        operation: str,
        scheme: str | None = None,
        *,
        resolved: Mapping[str, Any] | None = None,
    ) -> Any:
        """Call ``operation`` without arguments, as a command would, and return the result.

        With ``scheme``, the call sends that credential alone, so each ``login`` row of
        ``doctor`` proves its own scheme. ``resolved`` reuses settings already resolved, so
        the credential goes to the destination doctor checked and commands run only once.
        """
        options = self._client_options(args, io.StringIO(), resolved)
        options["response_validation"] = "off"
        if scheme is not None:
            only = AuthRequirement(((scheme,),))
            api = dataclasses.replace(
                api,
                operations=tuple(
                    dataclasses.replace(op, auth=only) if op.name == operation else op
                    for op in api.operations
                ),
            )
        return RuntimeClient(api, protocols=self.protocols, **options).call(operation, {})

    def _client_options(
        self, args: argparse.Namespace, err: TextIO, resolved: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        options = self._shared_options(args, err, resolved)
        hooks = self._call_hooks(args)
        if hooks:
            options["hooks"] = hooks
        return options

    def _login_state(self, args: argparse.Namespace, api: Api) -> Any:
        """Return what decides how calls connect and sign in, to notice when it changes."""
        settings = self._file_settings(getattr(args, "config", None))
        profile, _ = self.profile(args, settings)
        saved = self.profiles().settings(profile)
        try:
            store = self.credential_store(profile)
            logins = {scheme.name: store.load(scheme.name) for scheme in api.auth_schemes}
        except AuthError:
            logins = {}  # reported by the call that needs a saved login
        return settings, profile, saved, logins

    def _call_hooks(self, args: argparse.Namespace) -> tuple[Any, ...]:
        """Return the call hooks the extensions make for one command."""
        return tuple(
            hook
            for extension in self.loaded_extensions()
            if extension_method(extension, "hooks") is not None
            for hook in extension.hooks(args) or ()
        )

    def _shared_options(
        self, args: argparse.Namespace, err: TextIO, resolved: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        """Return the client options that do not depend on the command being run."""
        options = dict(resolved) if resolved is not None else self.resolve(args, err)[0]
        # The CLI builds the transport so the response cap also applies to clients
        # generated before ``max_response_bytes`` existed.
        options["transport"] = SafeHttpClient(
            allow_private=bool(options.get("allow_private")),
            timeout=float(options.get("timeout") or 30.0),
            max_bytes=options.pop("max_response_bytes"),
            insecure=bool(options.get("insecure")),
            trust=options.pop("trust", None),
            private=options.pop("private_access", None),
        )
        options.pop("insecure", None)  # clients generated before it existed do not take it
        if getattr(args, "dry_run", False):
            options["transport"] = DryRunTransport()
            options["auth"] = PlaceholderAuth(
                EnvAuth(self.env_prefix, self.env),
                self.env,
                fill_all=getattr(args, "placeholders", False),
            )
            options["middleware"] = (_show_masked_url,)
        elif getattr(args, "verbose", False):
            secrets = self._secrets() + self._resolved_secrets(options.get("auth"))
            options["middleware"] = (Retry(), Trace(err, secrets))
        return options

    def _resolved_secrets(self, chain: Any) -> tuple[str, ...]:
        """Return static secrets the chain hands out (command output, saved logins)."""
        if not isinstance(chain, ChainAuth) or self.model is None:
            return ()
        found = []
        for scheme in self.model().auth_schemes:
            try:
                secret = chain.credential(scheme)
            except AuthError:
                continue
            if isinstance(secret, Credential) and secret.secret:
                found.append(secret.secret)
        return tuple(found)

    def _secrets(self) -> tuple[str, ...]:
        """Return credential values from the environment, to mask in logs."""
        # Without personas, <PREFIX>_PERSONA may be an older CLI's credential.
        keys = SETTINGS_KEYS if self.personas else SETTINGS_KEYS - {"persona"}
        settings = {f"{self.env_prefix}_{key.upper()}" for key in keys}
        return tuple(
            value
            for key, value in self.env.items()
            if key.startswith(self.env_prefix + "_") and key not in settings and value
        )

    def run(
        self,
        args: argparse.Namespace,
        make_client: Callable[[dict[str, Any]], Any],
        handler: Callable[[Any, argparse.Namespace], Any],
        *,
        stdout: TextIO | None = None,
        stderr: TextIO | None = None,
    ) -> int:
        """Execute one command and map failures to exit codes."""
        token = _error_format.set(self._args_error_mode(args))
        try:
            return self._run(args, make_client, handler, stdout, stderr)
        finally:
            _error_format.reset(token)

    def _run(
        self,
        args: argparse.Namespace,
        make_client: Callable[[dict[str, Any]], Any],
        handler: Callable[[Any, argparse.Namespace], Any],
        stdout: TextIO | None,
        stderr: TextIO | None,
    ) -> int:
        out = stdout or sys.stdout
        err = stderr or sys.stderr
        p = self.program
        fmt = "json"
        try:
            self.apply_defaults(args)
            fmt = self.output_format(args)
            self._guard_read_only(args)
            save = getattr(args, SAVE_DEST, None)
            target = check_destination(save) if save is not None else None
            self.compact_json(args, out)  # a bad setting fails before the request
            slim = self.slim if self.slim and self._switch(args, "slim") else ()
            options = self._client_options(args, err)
            client = make_client(options)
            extract = getattr(args, "extract", None)
            fields = getattr(args, "pick", None)
            parse_picks(fields or "")  # a bad path fails before the request
            if extract:
                select(None, extract)
            asked = self._picker(args, items=self._pages(args), extract=extract)
            self.refuse_picks(asked, options.get("hooks") or (), slim)
            caught: list[warnings.WarningMessage] = []
            streamed = items = picked = False
            try:
                with warnings.catch_warnings(record=True) as recorder:
                    warnings.simplefilter("always", ResponseValidationWarning)
                    try:
                        result = handler(client, args)
                        if isinstance(result, bytearray):
                            result = bytes(result)
                        if isinstance(result, Iterable) and not isinstance(
                            result, dict | list | str | bytes
                        ):
                            if fmt == "jsonl" and not extract and target is None:
                                streamed = True
                                for item in self._rows(args, result, slim, err):
                                    out.write(_jsonl(item))
                                    out.write("\n")
                                    out.flush()
                            elif fields and not extract and self._reads(args):
                                picked = True
                                result = list(self._rows(args, result, slim, err))
                            else:
                                items = True
                                result = list(result)
                    finally:
                        caught.extend(recorder)
            finally:
                # Outside the recording context, so replayed warnings are not re-captured.
                self._report_mismatches(caught, err)
            if streamed:
                return EXIT_OK
            keep = None if picked else self._picker(args, items=items, extract=extract)
            result = result if picked else drop_keys(result, slim, keep)
            if extract:
                found = self._picked(
                    args, partial(select, result, extract, strict=True), err, _MISSING
                )
                if found is _MISSING:
                    keep = None  # its keys belong to what the extract would have found
                else:
                    result = found
            if keep:
                whole = result
                result = self._picked(args, lambda: keep.result(whole), err, whole)
        except DryRun as dry:
            render(
                dry.describe(),
                fmt if fmt != "table" else "json",
                out,
                compact=self.compact_json(args, out),
            )
            return EXIT_OK
        except CodapactError as error:
            dry_run = getattr(args, "dry_run", False)
            if (
                isinstance(error, AuthError)
                and dry_run
                and not getattr(args, "placeholders", False)
            ):
                args.placeholders = True  # show where the missing credential would go
                return self._run(args, make_client, handler, stdout, stderr)
            if isinstance(error, UntrustedCertificateError):
                return self._certificate_error(args, error, err)
            return self.failure(error, args).emit(p, err)
        if isinstance(result, WireText):
            exact = result.lossy or target is not None or fmt == "raw"
            result = result.raw if exact else str(result)
        if target is not None:
            return self._save(args, result, fmt, target, out, err)
        if isinstance(result, bytes) and fmt != "raw" and not is_text(result):
            words = getattr(args, "command_words", "") or "COMMAND"
            return Failure(
                "usage",
                f"the result is a file of {len(result)} bytes, which cannot be printed as text"
                + self._already_sent(args),
                EXIT_USAGE,
                hint=f"save it with {p} --save FILE {words} ..."
                if self.saves_files()
                else f"{p} -o raw {words} ... writes it to stdout as it is",
            ).emit(p, err)
        render(result, fmt, out, compact=self.compact_json(args, out))
        return EXIT_OK

    def _save(
        self,
        args: argparse.Namespace,
        result: Any,
        fmt: str,
        target: Path,
        out: TextIO,
        err: TextIO,
    ) -> int:
        """Write the result to ``target`` and print where it went.

        Bytes and text are written as they are, anything else in the output format.
        """
        if isinstance(result, bytes):
            data = result
        elif isinstance(result, str):
            data = result.encode("utf-8", JSON_ESCAPE)
        else:
            text = io.StringIO()
            render(result, fmt, text, compact=self.compact_json(args, text))
            data = text.getvalue().encode("utf-8", JSON_ESCAPE)
        try:
            write_new(target, data)
        except CodapactError as error:
            message = f"{error}{self._already_sent(args)}"
            return Failure("usage", message, EXIT_USAGE).emit(self.program, err)
        saved = {"saved": str(target.absolute()), "bytes": len(data)}
        render(saved, fmt, out, compact=self.compact_json(args, out))
        return EXIT_OK

    @staticmethod
    def _already_sent(args: argparse.Namespace) -> str:
        """Warn that a command whose result was lost has already changed data."""
        if CliRuntime._reads(args):
            return ""
        return "; the request was already sent, so running it again repeats the change"

    @staticmethod
    def _reads(args: argparse.Namespace) -> bool:
        return bool((getattr(args, "meta", None) or {}).get("read_only", True))

    @staticmethod
    def _pages(args: argparse.Namespace) -> bool:
        """Whether the command follows pages and returns their items."""
        paginated = (getattr(args, "meta", None) or {}).get("paginated")
        return bool(paginated and getattr(args, "all", False))

    @staticmethod
    def refuse_picks(keep: Picker | None, hooks: Sequence[Any], slim: Sequence[str]) -> None:
        """Refuse, before the request, picked keys the contract does not allow.

        Not when one of the call's ``hooks`` runs on the result: it may add keys.
        """
        # Without before(), it has after() or is yet to be made from a factory or a name.
        same = all(
            extension_method(hook, "before") and not extension_method(hook, "after")
            for hook in hooks
        )
        if keep and same:
            keep.refuse_forbidden(slim)

    def _rows(
        self, args: argparse.Namespace, items: Iterable[Any], slim: Sequence[str], err: TextIO
    ) -> Iterator[Any]:
        """Yield items across pages as they are printed, without the keys not asked for."""
        keep = self._picker(args, items=True)
        if keep is None:
            yield from (drop_keys(item, slim) for item in items)
            return
        rows = (keep.item(drop_keys(item, slim, keep)) for item in items)
        if self._reads(args):
            yield from keep.settled(rows)
        else:
            yield from rows
            self._picked(args, keep.check, err)

    def _picked(
        self,
        args: argparse.Namespace,
        pick: Callable[[], Any],
        err: TextIO,
        otherwise: Any = None,
    ) -> Any:
        """Return what ``pick`` returns; after a change, a key it misses is only a warning."""
        try:
            return pick()
        except PickError as error:
            if self._reads(args):
                raise
            # The change is made: failing now would invite a second one.
            print(f"{self.program}: warning: {error}", file=err)
            return otherwise

    def _picker(
        self, args: argparse.Namespace, *, items: bool = False, extract: str | None = None
    ) -> Picker | None:
        """Return what applies ``--pick`` to the command's results."""
        operation = str((getattr(args, "meta", None) or {}).get("operation"))
        fields = getattr(args, "pick", None)
        return picker(fields, self.model, operation, items=items, extract=extract)

    def failure(self, error: CodapactError, args: argparse.Namespace) -> Failure:
        """Say what went wrong with a command, in terms of what the caller typed."""
        p = self.program
        if isinstance(error, ResponseValidationError):
            hint = "--response-validation warn prints the data anyway"
            message = f"response does not match the contract: {error}"
            return Failure("contract", message, EXIT_API, hint=hint)
        if isinstance(error, ValidationError):
            if error.path.startswith("$result"):
                message = f"response does not match the contract: {error}"
                return Failure("contract", message, EXIT_API)
            groups = (getattr(args, "meta", None) or {}).get("requires_one_of") or ()
            message = describe_invalid(error, getattr(args, "flags", None) or {}, groups)
            return Failure("usage", f"invalid input: {message}", EXIT_USAGE)
        if isinstance(error, AuthError):
            return Failure("auth", str(error), EXIT_AUTH, hint=f"run {p} doctor")
        if isinstance(error, ResponseTooLargeError):
            hint = (
                f"raise the limit with {self.env_prefix}_MAX_RESPONSE_BYTES or "
                "max_response_bytes in the settings file"
            )
            return Failure("transport", str(error), EXIT_TRANSPORT, hint=hint)
        if isinstance(error, UntrustedCertificateError):
            hint = self._certificate_hint(args, error)
            return Failure("certificate", str(error), EXIT_TRANSPORT, hint=hint)
        if isinstance(error, PrivateAddressError):
            hint = self._private_hint(args, error)
            details = None
            if _error_format.get() == "json":
                details = {"server": error.server, "addresses": list(error.addresses)}
            return Failure("transport", str(error), EXIT_TRANSPORT, hint=hint, details=details)
        if isinstance(error, TransportError):
            hint = f"run {p} doctor to check the base URL, proxy, and connectivity"
            return Failure("transport", str(error), EXIT_TRANSPORT, hint=hint)
        if isinstance(error, ApiError):
            auth = error.status in (401, 403)
            return Failure(
                "auth" if auth else "api",
                _named(error, error.operation, args),
                EXIT_AUTH if auth else EXIT_API,
                status=error.status,
                details=error.payload,
                hint=f"run {p} doctor to check credentials" if auth else None,
            )
        if isinstance(error, GraphQLResponseError):
            message = _named(error, error.operation, args)
            return Failure("api", message, EXIT_API, details=error.errors)
        return Failure("usage", str(error), EXIT_USAGE)


@dataclass(frozen=True, slots=True)
class Failure:
    """Why a command failed: what an error message, or an MCP tool result, reports."""

    kind: str
    message: str
    code: int
    hint: str | None = None
    status: int | None = None
    details: Any = None

    def emit(self, program: str, err: TextIO) -> int:
        """Report the failure on ``err`` and return the exit code."""
        return emit_error(
            program,
            self.kind,
            self.message,
            self.code,
            err,
            hint=self.hint,
            details=self.details,
            status=self.status,
        )


def _named(error: Exception, operation: str, args: argparse.Namespace) -> str:
    """Name the command the person typed instead of the library operation."""
    words = getattr(args, "command_words", "")
    message = str(error)
    if words and operation and message.startswith(operation):
        return f"{words}{message[len(operation) :]}"
    return message


class DryRun(Exception):  # noqa: N818 - control flow, not an error condition
    """Raised by ``DryRunTransport`` to stop at the first request."""

    def __init__(self, request: HttpRequest) -> None:
        """Keep the request."""
        super().__init__(request.method)
        self.request = request

    def describe(self) -> dict[str, Any]:
        """Return the request as printable data, with credentials masked."""
        request = self.request
        headers = {
            key: ("Basic <masked>" if value.startswith("Basic ") else value)
            for key, value in request.headers.items()
        }
        found: dict[str, Any] = {"method": request.method, "url": request.url, "headers": headers}
        if request.body is not None:
            try:
                found["body"] = json.loads(request.body)
            except ValueError:
                found["body"] = request.body.decode("utf-8", errors="replace")
        return found


class DryRunTransport:
    """Transport that never sends: it raises ``DryRun`` with the request."""

    def send(self, request: HttpRequest) -> HttpResponse:
        """Stop at the first request."""
        raise DryRun(request)


@dataclass(frozen=True, slots=True)
class PlaceholderAuth:
    """Supply ``$VARIABLE`` placeholders so a dry run shows where credentials go.

    A placeholder stands in only for a credential that is set, so optional auth
    stays off the request when the person has none. If no alternative of the
    requirement can then be met, every scheme gets a placeholder, which shows
    where the missing credential would go.
    """

    env: EnvAuth
    environ: Mapping[str, str] = field(default_factory=dict)
    fill_all: bool = False

    def credential(self, scheme: AuthScheme) -> Secret | None:
        """Return a placeholder naming the variable, never the secret."""
        if scheme.kind is AuthKind.CUSTOM:
            return FunctionAuthenticator(_unchanged)
        variable = self.env.variable(scheme)
        if scheme.kind.value == "basic":
            names = (f"{variable}_USERNAME", f"{variable}_PASSWORD")
            if not self.fill_all and not all(self.environ.get(n) for n in names):
                return None
            return Credential(f"${variable}_PASSWORD", f"${variable}_USERNAME")
        if not self.fill_all and not self.environ.get(variable):
            return None
        return Credential("$" + variable)


def _unchanged(request: HttpRequest, scheme: AuthScheme) -> HttpRequest:
    """Leave a dry-run request as is: custom schemes run only for real requests."""
    return request


@dataclass(frozen=True, slots=True)
class Trace:
    """Middleware that logs each HTTP exchange to a stream (``--verbose``)."""

    stream: TextIO
    secrets: tuple[str, ...] = ()

    def __call__(self, request: HttpRequest, context: CallContext, call_next: Next) -> HttpResponse:
        """Log the request line, then the status, size, and elapsed time."""
        url = context.trace_url(request.url) if context.trace_url is not None else request.url
        for secret in sorted(self.secrets, key=len, reverse=True):
            for form in {secret, quote(secret, safe=""), quote_plus(secret)}:
                url = url.replace(form, "***")
        print(f"> {request.method} {url}", file=self.stream)
        started = time.monotonic()
        response = call_next(request)
        elapsed = (time.monotonic() - started) * 1000
        size = len(response.body)
        print(f"< {response.status} ({size} bytes, {elapsed:.0f} ms)", file=self.stream)
        return response


def _show_masked_url(request: HttpRequest, context: CallContext, call_next: Next) -> HttpResponse:
    """Dry-run middleware: the printed request shows ``format: password`` values masked."""
    url = context.trace_url(request.url) if context.trace_url is not None else request.url
    return call_next(HttpRequest(request.method, url, request.headers, request.body))


def _abbreviates(word: str, flag: str) -> bool:
    """Whether argparse reads ``word`` as ``flag`` (``--pers`` for ``--persona``)."""
    return len(word) >= len("--pers") and flag.startswith(word)


def _site_url(url: str) -> str:
    """``site.example/`` → ``https://site.example``, as ``auth login`` saves it."""
    url = url.strip().rstrip("/")
    return url if "://" in url else "https://" + url


def _on_off(value: Any, key: str, where: str) -> bool:
    """Read an on/off setting; anything unclear is an error rather than a silent "off"."""
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    raise CodapactError(f"{key} ({where}) must be true or false")


def _has_trust_commands(parser: argparse.ArgumentParser) -> bool:
    """Whether ``trust`` is this CLI's own command, not one of the API's."""
    commands = cli_tools.subcommands(parser)
    group = commands.choices.get("trust") if commands is not None else None
    actions = cli_tools.subcommands(group) if group is not None else None
    return actions is not None and actions.dest == "trust_action"


def _connect_timeout(options: Mapping[str, Any]) -> float:
    """Return how long to wait for a server that is only connected to."""
    return min(float(options.get("timeout") or 10.0), 10.0)


def _interactive() -> bool:
    """Whether a person can answer prompts: stdin and stderr are both terminals."""
    try:
        return sys.stdin.isatty() and sys.stderr.isatty()
    except (AttributeError, ValueError):  # replaced or closed streams
        return False


def _console() -> bool:
    """Whether a person sees stderr and answers on stdin.

    Stricter than ``_interactive``: on Windows the null device claims to be a terminal, and
    a hidden question must not take its answer from whatever was typed ahead.
    """
    return _interactive() and (
        sys.platform != "win32" or (_windows_console(sys.stdin) and _windows_console(sys.stderr))
    )


def _global_options(parser: argparse.ArgumentParser) -> list[dict[str, Any]]:
    found = []
    for action in parser._actions:
        if not action.option_strings or action.dest in {"help", "version"}:
            continue
        entry: dict[str, Any] = {"flags": list(action.option_strings), "description": action.help}
        if action.choices is not None:
            entry["choices"] = list(action.choices)
        found.append(entry)
    return found


def _actions(parser: argparse.ArgumentParser) -> Iterator[argparse.Action]:
    """Yield every action of ``parser`` and of its nested subcommand parsers."""
    for action in parser._actions:
        yield action
        if isinstance(action, argparse._SubParsersAction):
            for sub in dict.fromkeys(action.choices.values()):
                yield from _actions(sub)


def _exclusive_groups(
    parser: argparse.ArgumentParser,
) -> Iterator[argparse._MutuallyExclusiveGroup]:
    """Yield the mutually exclusive groups of ``parser`` and its subcommand parsers."""
    yield from parser._mutually_exclusive_groups
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for sub in dict.fromkeys(action.choices.values()):
                yield from _exclusive_groups(sub)


MAX_REPORTED_MISMATCHES = 5


def _mismatch_lines(program: str, caught: list[warnings.WarningMessage]) -> list[str]:
    messages = [str(w.message) for w in caught if issubclass(w.category, ResponseValidationWarning)]
    lines = [
        f"{program}: warning: response does not match the contract: {m}"
        for m in messages[:MAX_REPORTED_MISMATCHES]
    ]
    if len(messages) > MAX_REPORTED_MISMATCHES:
        lines.append(f"{program}: warning: {len(messages) - MAX_REPORTED_MISMATCHES} more")
    return lines


def describe_invalid(
    error: ValidationError, flags: dict[str, str], groups: Sequence[Sequence[str]] = ()
) -> str:
    """Restate a validation error in terms of command-line options.

    ``flags`` maps argument source paths (``body.account.name``) to options
    (``--name``). The operation name that leads every path is dropped. ``groups`` are the
    command's ``requires_one_of``: what a parameter that is missing altogether needs.
    """
    parts = error.path.split(".")
    path = parts[1:] if len(parts) > 1 else parts
    detail = str(error).removeprefix(f"{error.path}: ")
    for size in range(len(path), 0, -1):
        key = ".".join(path[:size])
        if key in flags:
            rest = ".".join(path[size:])
            return f"{flags[key]}{'.' + rest if rest else ''}: {detail}"
    key = ".".join(path)
    options = sorted(flag for source, flag in flags.items() if source.startswith(key + "."))
    if options and detail == "is required":
        needed = [group for group in groups if set(group) <= set(options)] or [options]
        return f"requires {', and '.join(' or '.join(group) for group in needed)}"
    if error.needs_one_of:
        found = [flags.get(f"{key}.{name}") for name in error.needs_one_of]
        if all(found):
            return f"requires {' or '.join(map(str, found))}"
    return str(error)


_EXTRACT_SYNTAX = "--extract takes a dotted path: a.b, a[0], a[-1], a[] (not JMESPath)"
_MISSING = object()


def select(value: Any, extract: str, *, strict: bool = False) -> Any:
    """Return the part of ``value`` at a dotted path.

    ``a.b`` reads keys, ``a[0]`` / ``a[-1]`` index a list, and ``a[]`` maps the
    rest of the path over every element (the result is then a list). A part that
    is absent reads as ``None``; with ``strict``, a path that matches nothing at
    all raises instead, naming the step that failed.
    """
    current: list[Any] = [value]
    spread = False
    miss: tuple[str, Any] | None = None  # first step that found nothing, and what it looked in
    for number, raw in enumerate(extract.split(".")):
        step = STEP.fullmatch(raw)
        if step is None:
            raise CodapactError(f"invalid --extract step {raw!r}; {_EXTRACT_SYNTAX}")
        key, index = step.group("key"), step.group("index")
        nxt: list[Any] = []
        for item in current:
            parent = item
            if key and item is not _MISSING:
                item = item.get(key, _MISSING) if isinstance(item, dict) else _MISSING
                parent = parent if item is _MISSING else item
            if index == "[]":
                if isinstance(item, list):
                    nxt.extend(item)
                    continue
                item = _MISSING
            elif index and item is not _MISSING:
                position = int(index[1:-1])
                ok = isinstance(item, list) and -len(item) <= position < len(item)
                item = item[position] if ok else _MISSING
            if item is _MISSING and parent is not _MISSING and miss is None:
                miss = (".".join(extract.split(".")[: number + 1]), parent)
            if item is not _MISSING or index != "[]":
                nxt.append(item)
        current = nxt
        spread = spread or index == "[]"
    if strict and miss is not None and all(item is _MISSING for item in current):
        raise PickError(_no_match(extract, *miss))
    found = [None if item is _MISSING else item for item in current]
    return found if spread else found[0]


def _no_match(extract: str, path: str, parent: Any) -> str:
    """Explain a ``--extract`` that matched nothing."""
    message = f"--extract {extract!r} matched nothing at {path!r}"
    if isinstance(parent, dict) and parent:
        keys = list(parent)
        more = f", ... ({len(keys)} keys)" if len(keys) > 12 else ""
        message += f"; available keys: {', '.join(map(str, keys[:12]))}{more}"
    elif isinstance(parent, list):
        message += f"; that is a list of {len(parent)}, index it with [N] or []"
    if re.search(r"[()@|*?=!&\s'\"`]", extract):
        message += f"; {_EXTRACT_SYNTAX}"
    return message


def render(value: Any, fmt: str, out: TextIO, *, compact: bool = False) -> None:
    """Print a result in the requested format; ``compact`` JSON has no whitespace."""
    if value is None:
        return
    if fmt == "raw" and isinstance(value, str | bytes):
        if isinstance(value, bytes):
            out.flush()
            sys.stdout.buffer.write(value)
        else:
            out.write(value if value.endswith("\n") else value + "\n")
        return
    if isinstance(value, bytes):
        value = value.decode("utf-8")  # never replace characters: that ruins a file
    if fmt == "jsonl":
        items = value if isinstance(value, list) else (_rows(value) or [value])
        for item in items:
            out.write(_jsonl(item) + "\n")
        return
    if fmt == "yaml":
        out.write(yaml.safe_dump(value, sort_keys=False, allow_unicode=True))
        return
    if fmt == "table":
        out.write(table(value))
        return
    if compact:
        out.write(json.dumps(value, separators=(",", ":"), ensure_ascii=False, default=str) + "\n")
        return
    out.write(json.dumps(value, indent=2, ensure_ascii=False, default=str) + "\n")


def _jsonl(value: Any) -> str:
    """One JSON Lines record: compact, like every other machine-read JSON output."""
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, default=str)


def table(value: Any) -> str:
    """Render a list of objects (or the single list inside a wrapper) as aligned columns."""
    rows = _rows(value)
    if rows is None:
        return json.dumps(value, indent=2, ensure_ascii=False, default=str) + "\n"
    if not rows:
        return ""
    columns: list[str] = []
    nested: set[str] = set()
    for row in rows:
        for key, cell in row.items():
            if isinstance(cell, dict | list):
                nested.add(key)
            elif key not in columns:
                columns.append(key)
    columns = [c for c in columns if c not in nested]
    cells = [[_cell(row.get(c)) for c in columns] for row in rows]
    widths = [max(len(c), *(len(r[i]) for r in cells)) for i, c in enumerate(columns)]
    lines = ["  ".join(c.upper().ljust(w) for c, w in zip(columns, widths, strict=True))]
    lines += ["  ".join(v.ljust(w) for v, w in zip(r, widths, strict=True)) for r in cells]
    return "\n".join(line.rstrip() for line in lines) + "\n"


def _rows(value: Any) -> list[dict[str, Any]] | None:
    for _ in range(3):
        if isinstance(value, list):
            return value if all(isinstance(v, dict) for v in value) else None
        if isinstance(value, dict):
            lists = [v for v in value.values() if isinstance(v, list)]
            if len(lists) == 1:
                value = lists[0]
                continue
            nested = [v for v in value.values() if isinstance(v, dict)]
            if len(value) == 1 and nested:
                value = nested[0]
                continue
            return [value]
        return None
    return None


MAX_CELL = 60


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    text = " ".join(str(value).split())
    return text if len(text) <= MAX_CELL else text[: MAX_CELL - 1] + "…"


GUARDED_SWITCHES = ("--allow-private", "--insecure")
"""Options argparse must not take abbreviated: ``--all`` on a command without paging
would otherwise turn on ``--allow-private``. Both give up a protection."""


def _name_guarded_switches(parser: argparse.ArgumentParser, words: Sequence[str]) -> None:
    """Explain an unknown option that abbreviates a guarded switch, which never matches."""
    here = parser
    skip = False
    for word in words:
        if skip:  # the value of the option before it, not a command name
            skip = False
            continue
        if word == "--":
            return
        name, eq, _ = word.partition("=")
        if not name.startswith("-") or name == "-":
            sub = cli_tools.subcommands(here)
            if sub is not None and word in sub.choices:
                here = sub.choices[word]
            continue
        options = here._option_string_actions
        if name.startswith("--") and name not in options:
            found = {options[o] for o in options if o.startswith(name)}
            action = found.pop() if len(found) == 1 else None
        else:
            action = options.get(name[:2] if not name.startswith("--") else name)
            if action is not None and not name.startswith("--") and len(name) > 2:
                eq = "="  # -ojson carries its value
        skip = action is not None and action.nargs != 0 and not eq
        if name in options or not name.startswith("--"):
            continue
        for switch in GUARDED_SWITCHES:
            if switch.startswith(name) and name != switch:
                if name == "--all":
                    here.error("--all: give it after a paginated command's name")
                here.error(f"{name}: write {switch} in full")
