"""MCP tools made from the commands of a generated CLI, without any MCP library.

Every generated command is one tool: a tool call runs the same generated handler as the
command, so both send the same request. ``mcp_server`` serves these tools; this module
decides what they look like, which of them a server offers, and how clients are set up.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import importlib.metadata
import json
import math
import os
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from codapact.core.errors import CodapactError, expect
from codapact.model.api import Api
from codapact.model.types import Nullable
from codapact.runtime import cli_tools
from codapact.runtime.arguments import NULL
from codapact.runtime.saving import SAVE_DEST

ACCESS = ("read", "write", "all")
"""What a server may do: only read, also create and change, or also delete."""
TOOL_MODES = ("auto", "all", "search")
DIRECT_TOOLS = 50
"""Most tools ``auto`` lists one by one; beyond this, models pick tools less reliably."""
MAX_NAME = 64
"""Longest tool name every client accepts."""
MAX_DOCS = 1000
DEFAULT_RESULT_CHARS = 60_000
"""Default size limit of one result: about 20,000 tokens, below Claude Code's 25,000."""


@dataclass(frozen=True, slots=True)
class Tool:
    """One generated command as an MCP tool."""

    name: str
    title: str
    description: str
    effect: str
    """``read``, ``write``, or ``destructive``."""
    leaf: cli_tools.Leaf
    api: Api = field(repr=False)
    defaults: frozenset[str] = frozenset()
    """Arguments the settings file's ``defaults`` supply, so a call may leave them out."""

    @property
    def meta(self) -> Mapping[str, Any]:
        """The command's traits as the generator wrote them."""
        return self.leaf.parser.get_default("meta") or {}

    @property
    def command(self) -> str:
        """The CLI command the tool runs."""
        return " ".join(self.leaf.words)

    def schema(self) -> dict[str, Any]:
        """Return the JSON Schema of the tool's arguments."""
        operation = str(self.meta.get("operation"))
        sources = self.sources()
        properties: dict[str, Any] = {}
        defs: dict[str, Any] = {}
        required = []
        for argument in cli_tools.command_arguments(self.leaf):
            name = argument["name"]
            found = cli_tools.source_member(self.api, operation, sources[name])
            member = expect(found, f"the source of {name}")
            kind, null = member.type, bool(argument.get("nullable"))
            while isinstance(kind, Nullable) and not null:
                kind = kind.inner  # the request cannot carry null
            body = cli_tools.json_schema(self.api, kind, inputs=True, null=null)
            body.pop("$schema")
            defs.update(body.pop("$defs", {}))
            if "type" in body:
                body.pop("not", None)  # a plain type already excludes null
            if member.docs:
                body["description"] = member.docs
            if member.default is not None:
                body["default"] = member.default
            properties[name] = body
            if argument["required"] and name not in self.defaults:
                required.append(name)
        for name, body in self.extras().items():
            properties.setdefault(name, body)
        schema: dict[str, Any] = {
            "type": "object",
            "properties": properties,
            "additionalProperties": False,
        }
        if required:
            schema["required"] = required
        if defs:
            schema["$defs"] = defs
        return schema

    def sources(self) -> dict[str, str]:
        """Map argument names to the request fields they fill (``body.name``)."""
        flags = self.leaf.parser.get_default("flags") or {}
        by_flag = {flag: source for source, flag in flags.items()}
        return {
            a["name"]: by_flag[a["flag"]]
            for a in cli_tools.command_arguments(self.leaf)
            if a["flag"] in by_flag
        }

    def extras(self) -> dict[str, dict[str, Any]]:
        """Arguments the server adds to those of the API."""
        found: dict[str, dict[str, Any]] = {
            "pick": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Keep only these keys of the result, or of each object in its list, "
                'e.g. ["id", "name"]. Name keys inside others by path: "owner.name", "items[].id"',
            }
        }
        if self.meta.get("paginated"):
            found["max_items"] = {
                "type": "integer",
                "minimum": 1,
                "description": "Follow pages until this many items are read and return the "
                "items alone; omit for one page",
            }
        return found

    def missing(self, args: argparse.Namespace) -> list[str]:
        """Return the required arguments that ``args`` leaves out."""
        return [
            a["name"]
            for a in cli_tools.command_arguments(self.leaf)
            if a["required"] and getattr(args, "p_" + a["name"], None) is None
        ]

    def namespace(self, arguments: Mapping[str, Any], base: argparse.Namespace) -> Any:
        """Return the arguments as the command's handler reads them from the command line."""
        known = {a["name"]: a for a in cli_tools.command_arguments(self.leaf)}
        extras = {name: None for name in self.extras() if name not in known}
        unknown = sorted(set(arguments) - set(known) - set(extras))
        if unknown:
            close = [
                match
                for name in unknown
                for match in difflib.get_close_matches(name, [*known, *extras], n=1)
            ]
            hint = f"; did you mean {', '.join(close)}?" if close else ""
            raise CodapactError(f"unknown arguments: {', '.join(unknown)}{hint}")
        args = argparse.Namespace(**vars(base))
        for name, spec in known.items():
            value = arguments.get(name)
            if value is None and name in arguments:
                if not spec.get("nullable"):
                    raise CodapactError(f"{name} cannot be null; leave it out instead")
                value = NULL
            setattr(args, "p_" + name, value)
        names = {a["flag"]: name for name, a in known.items()}
        groups = [[names[f] for f in group] for group in self.meta.get("requires_one_of") or ()]
        args.meta = {**self.meta, "requires_one_of": groups}
        # Errors then name the tool's arguments, and settings-file defaults find them.
        args.flags = {source: name for name, source in self.sources().items()}
        args.command_words = self.name
        args.yes = True  # the client asks before it runs a tool marked destructive
        args.max_items = _count(arguments.get("max_items")) if "max_items" in extras else None
        args.all = args.max_items is not None
        args.pick = _keys(arguments.get("pick")) if "pick" in extras else None
        args.extract = None
        return args


def _count(value: Any) -> int | None:
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise CodapactError("max_items must be a whole number of at least 1")
    return value


def _keys(value: Any) -> str | None:
    if value is None:
        return None
    keys = [value] if isinstance(value, str) else value
    if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
        raise CodapactError("pick must be a list of keys")
    return ",".join(keys) or None


def build_tools(
    parser: argparse.ArgumentParser, api: Api, defaults: frozenset[str] = frozenset()
) -> list[Tool]:
    """Return a tool for every command the active persona shows, in command order."""
    leaves = list(cli_tools.leaves(parser))
    names = tool_names([leaf.words for leaf in leaves])
    tools = []
    for name, leaf in zip(names, leaves, strict=True):
        meta: Mapping[str, Any] = leaf.parser.get_default("meta") or {}
        if meta.get("read_only"):
            effect = "read"
        else:
            effect = "destructive" if meta.get("destructive") else "write"
        title = leaf.help.removeprefix("[deprecated] ").strip() or " ".join(leaf.words)
        tools.append(
            Tool(name, _cut(title, 120), _description(leaf, meta, api), effect, leaf, api, defaults)
        )
    return tools


def tool_names(commands: Sequence[tuple[str, ...]]) -> list[str]:
    """Name each command's tool, the same on every run and unique within the CLI.

    ``transactions list`` is ``transactions_list``. A name that is too long is cut and ends
    in a hash of the whole name, as does one that two commands would share.
    """
    plain = ["_".join(words).replace("-", "_") for words in commands]
    count = Counter(plain)
    found = []
    for words, name in zip(commands, plain, strict=True):
        if len(name) > MAX_NAME or count[name] > 1:
            digest = hashlib.sha256(" ".join(words).encode()).hexdigest()[:8]
            name = f"{name[: MAX_NAME - 9].rstrip('_')}_{digest}"
        found.append(name)
    return found


def _description(leaf: cli_tools.Leaf, meta: Mapping[str, Any], api: Api) -> str:
    operation = api.operation(str(meta.get("operation")))
    text = operation.docs.strip() or leaf.help or " ".join(leaf.words)
    if meta.get("deprecated"):
        text = f"Deprecated. {text}"
    text = _cut(text, MAX_DOCS)
    # Said in words: model APIs refuse a tool whose schema has ``anyOf`` at the top.
    for group in meta.get("requires_one_of") or ():
        names = [flag.removeprefix("--").replace("-", "_") for flag in group]
        text += f"\n\nGive at least one of: {', '.join(names)}."
    return text


def _cut(text: str, size: int) -> str:
    return text if len(text) <= size else text[: size - 1].rstrip() + "…"


def allowed_access(asked: str | None, default: str, read_only: bool) -> str:
    """Return the access level in effect; read-only mode never offers more than ``read``."""
    if not read_only:
        return asked or default
    if asked not in (None, "read"):
        raise CodapactError(f"--access {asked} contradicts read-only mode, which is on")
    return "read"


def offered(tools: Sequence[Tool], access: str) -> list[Tool]:
    """Return the tools a server with this access level lists and runs."""
    effects = {
        "read": {"read"},
        "write": {"read", "write"},
        "all": {"read", "write", "destructive"},
    }[access]
    return [tool for tool in tools if tool.effect in effects]


# ---------------------------------------------------------------- search

_WORD = re.compile(r"[a-z0-9]+")
_NOISE = frozenset({"a", "an", "and", "by", "for", "from", "in", "of", "on", "or", "the", "to"})


def _words(text: str) -> list[str]:
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text).lower()
    return [_stem(word) for word in _WORD.findall(spaced) if word not in _NOISE]


def _stem(word: str) -> str:
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    return word[:-1] if len(word) > 3 and word.endswith("s") and word[-2] not in "su" else word


class ToolIndex:
    """Find tools by what they do: a word counts more in a name, and when it is rare."""

    def __init__(self, tools: Sequence[Tool]) -> None:
        """Index names, titles, descriptions and argument names."""
        self.tools = {tool.name: tool for tool in tools}
        self._weights: dict[str, dict[str, float]] = {}
        for tool in tools:
            weights: dict[str, float] = {}
            arguments = " ".join(tool.sources())
            for text, weight in (
                (arguments, 1.0),
                (tool.description, 1.0),
                (tool.title, 2.0),
                (tool.command, 4.0),
            ):
                for word in _words(text):
                    weights[word] = max(weight, weights.get(word, 0.0))
            self._weights[tool.name] = weights
        seen = Counter(word for weights in self._weights.values() for word in weights)
        self._rarity = {w: math.log(1 + len(tools) / count) for w, count in seen.items()}

    def find(self, query: str, limit: int) -> list[Tool]:
        """Return the best matches; the tool whose name is the query comes first."""
        words = set(_words(query))
        scores = {
            name: sum(weights.get(word, 0.0) * self._rarity.get(word, 0.0) for word in words)
            for name, weights in self._weights.items()
        }
        if query.strip() in scores:
            scores[query.strip()] = math.inf
        # Of equal matches, the tool with the shortest name fits the query most closely.
        ranked = sorted((n for n in scores if scores[n]), key=lambda n: (-scores[n], len(n)))
        return [self.tools[name] for name in ranked[:limit]]


# ---------------------------------------------------------------- commands and client setup

CLIENTS: dict[str, str] = {
    # These load tools on demand, so every tool can be listed: each keeps its own
    # description and its own permission.
    "claude-code": "all",
    "codex": "all",
    "copilot": "all",
    # These put every listed tool in front of the model at once.
    "claude-desktop": "auto",
    "cursor": "auto",
    "vscode": "auto",
}


def add_mcp_commands(
    commands: argparse._SubParsersAction[Any],
    program: str,
    settings: Mapping[str, Any],
    add_globals: Callable[[argparse.ArgumentParser], None],
) -> None:
    """Add ``mcp serve`` and ``mcp config``."""
    group = commands.add_parser(
        "mcp",
        help="run as a local MCP server, or print how to add it to an MCP client",
        description="Offer this CLI's commands to an MCP client as tools. "
        f"Example: {program} mcp config --client claude-code",
    )
    actions = group.add_subparsers(dest="mcp_action", metavar="ACTION", required=True)
    serve = actions.add_parser(
        "serve",
        help="serve MCP on stdin and stdout",
        description="Serve MCP on stdin and stdout until the client closes them. MCP clients "
        "run this; sign in first with the auth login command. Global options such as "
        "--profile apply to every call.",
        conflict_handler="resolve",
    )
    config = actions.add_parser(
        "config",
        help="print the setup for an MCP client",
        description="Print the command or settings that add this server to an MCP client. "
        "Nothing is changed.",
        conflict_handler="resolve",
    )
    # Global options come first: where an extension has an option of the same name, the
    # one of ``mcp`` replaces it here, and its own ``dest`` keeps the two values apart.
    add_globals(serve)
    add_globals(config)
    config.add_argument(
        "--client",
        dest="mcp_client",
        choices=tuple(CLIENTS),
        required=True,
        help="the MCP client",
    )
    for sub in (serve, config):
        sub.add_argument(
            "--access",
            dest="mcp_access",
            choices=ACCESS,
            help="read: tools that only read; write: also create and change; all: also delete "
            f"(default: {settings.get('access') or 'read'})",
        )
        sub.add_argument(
            "--tools",
            dest="mcp_tools",
            choices=TOOL_MODES,
            help="all: one tool per command; search: tools that find and call them; auto: all "
            f"up to {DIRECT_TOOLS} (default: "
            f"{'by client' if sub is config else settings.get('tools') or 'auto'})",
        )
        sub.set_defaults(builtin="mcp")
    serve.add_argument(
        "--max-result-chars",
        dest="mcp_max_chars",
        type=int,
        default=DEFAULT_RESULT_CHARS,
        metavar="N",
        help="cut a longer result and say so (default: %(default)s)",
    )


def refuse_output_options(args: argparse.Namespace) -> None:
    """Refuse options that shape a command's printed output: a tool call has its own."""
    for name in ("output", "extract", "pick"):
        if getattr(args, name, None) is not None:
            raise CodapactError(f"--{name} does not apply to mcp; a tool call takes pick instead")
    if getattr(args, SAVE_DEST, None) is not None:
        raise CodapactError("--save does not apply to mcp; a tool call returns its result")


def passed_on(parser: argparse.ArgumentParser, args: argparse.Namespace) -> list[str]:
    """Return the global options given to ``mcp config``, for ``mcp serve`` to repeat.

    ``parser`` is the program's own: it has the options an ``mcp`` option hides later on.
    """
    words: list[str] = []
    for action in parser._actions:
        value = getattr(args, action.dest, None)
        if (
            not action.option_strings
            or action.dest in ("help", "error_format")
            or value is None
            or value == action.default
        ):
            continue
        if action.dest == "config":
            value = os.path.abspath(value)  # the client starts the server in another folder
        words += _as_words(action, value)
    return words


def _as_words(action: argparse.Action, value: Any) -> list[str]:
    """Write an option the way it is typed."""
    flag = next((o for o in action.option_strings if o.startswith("--")), action.option_strings[0])
    if isinstance(action, argparse.BooleanOptionalAction):
        return [flag if value else "--no-" + flag.removeprefix("--")]
    if action.nargs == 0:
        return [flag]
    if isinstance(value, list | tuple):
        if isinstance(action, argparse._AppendAction):
            return [word for item in value for word in (flag, str(item))]
        return [flag, *(str(item) for item in value)]
    text = str(value)
    return [f"{flag}={text}"] if text.startswith("-") else [flag, text]


def installed_from(distribution: str) -> str | None:
    """Return where a package came from when that was not the package index (PEP 610)."""
    try:
        text = importlib.metadata.distribution(distribution).read_text("direct_url.json")
    except (importlib.metadata.PackageNotFoundError, ValueError):
        return None
    if not text:
        return None
    found = json.loads(text)
    url = str(found["url"])
    if vcs := found.get("vcs_info"):
        revision = vcs.get("requested_revision")
        url = f"{vcs['vcs']}+{url}" + (f"@{revision}" if revision else "")
    if folder := found.get("subdirectory"):
        url += f"#subdirectory={folder}"
    return url


def launch(program: str, distribution: str, extra: str = "[mcp]") -> list[str]:
    """Return the command line that runs the program, from where this copy came from."""
    package = distribution or program
    source = installed_from(package)
    if source is None and not extra and package == program:
        return ["uvx", program]
    requirement = package + extra + (f" @ {source}" if source else "")
    return ["uvx", "--from", requirement, program]


def launch_line(
    program: str, distribution: str, extra: str = "[mcp]", options: Sequence[str] = ()
) -> str:
    """Return ``launch`` as one line to type."""
    return " ".join(
        word if _PLAIN.fullmatch(word) else f'"{word}"'
        for word in (*launch(program, distribution, extra), *options)
    )


def client_config(
    program: str,
    distribution: str,
    client: str,
    tools: str | None,
    options: Sequence[str] = (),
    global_options: Sequence[str] = (),
) -> str:
    """Return the setup of one MCP client: a command to run, or settings to paste."""
    words = [*launch(program, distribution), *global_options, "mcp", "serve"]
    words += ["--tools", tools or CLIENTS[client], *options]
    command, *rest = words
    if client in ("claude-code", "copilot"):
        line = " ".join(_quoted(word) for word in words)
        adds = (
            "claude mcp add --scope user --transport stdio"
            if client == "claude-code"
            else ("copilot mcp add")
        )
        return f"{adds} {program} -- {line}\n"
    if client == "codex":
        # The first start may download packages, which Codex's 10 seconds do not cover.
        return (
            f"# ~/.codex/config.toml\n[mcp_servers.{program}]\ncommand = {_toml(command)}\n"
            f"args = {_toml(rest)}\nstartup_timeout_sec = 60\n"
        )
    server: dict[str, Any] = {"command": command, "args": rest}
    if client == "vscode":
        body = {"servers": {program: {"type": "stdio", **server}}}
    else:
        body = {"mcpServers": {program: server}}
    return json.dumps(body, indent=2) + "\n"


def _toml(value: Any) -> str:
    """Write text or a list of texts as TOML: JSON, but for how it escapes characters."""
    text = json.dumps(value, ensure_ascii=False)
    return re.sub(r"[^ -~]", lambda found: f"\\U{ord(found.group()):08X}", text)


_PLAIN = re.compile(r"[A-Za-z0-9_.:/=@,+-]+")


def _quoted(word: str) -> str:
    """Quote a word the way POSIX shells, PowerShell and cmd.exe all read it."""
    if _PLAIN.fullmatch(word):
        return word
    # A backslash is itself inside double quotes unless it is doubled or before the quote.
    if re.search(r'["$`%!\r\n]|\\\\|\\$', word):
        raise CodapactError(f"{word!r} cannot be quoted for every shell; add it by hand")
    return f'"{word}"'


__all__ = [
    "ACCESS",
    "CLIENTS",
    "DEFAULT_RESULT_CHARS",
    "DIRECT_TOOLS",
    "TOOL_MODES",
    "Tool",
    "ToolIndex",
    "add_mcp_commands",
    "allowed_access",
    "build_tools",
    "client_config",
    "launch",
    "launch_line",
    "offered",
    "passed_on",
    "refuse_output_options",
    "tool_names",
]
