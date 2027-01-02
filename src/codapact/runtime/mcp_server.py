"""``<program> mcp serve``: a generated CLI's commands as a local MCP server.

One process serves one client over stdin and stdout, signed in as the person who starts it.
Calls run side by side in threads and share the connection settings and credentials; each
gets its own client and hooks, as each command does. Needs the ``mcp`` extra.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import threading
import traceback
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any, TextIO

import anyio
import anyio.to_thread
import mcp_types as types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.shared.exceptions import MCPError

from codapact.core.errors import CodapactError
from codapact.model.api import Api, AuthScheme, Operation
from codapact.runtime.abstractions import AuthProvider, Secret
from codapact.runtime.cli import (
    EXIT_AUTH,
    CliRuntime,
    DryRun,
    Failure,
)
from codapact.runtime.errors import AuthError, CredentialCommandError, GraphQLResponseError
from codapact.runtime.mcp_tools import (
    DIRECT_TOOLS,
    Tool,
    ToolIndex,
    build_tools,
    launch_line,
    offered,
)
from codapact.runtime.picking import Picker, PickError, drop_keys, parse, picker
from codapact.runtime.protocols.base import MISMATCHES
from codapact.runtime.protocols.http import WireText, redact_secrets

MAX_PARALLEL = 8
MAX_FOUND = 20
MAX_REPORTED = 5
MADE = "The change is made; do not repeat the call. {}"


@dataclass(frozen=True, slots=True)
class Outcome:
    """What a tool call returns: text for the model, and whether the call failed."""

    text: str
    failed: bool = False
    partial: bool = False
    """Whether reading stopped early because the result is already too long to show."""
    note: str = ""
    """What the model should know about a result that is not quite what it asked for."""


@dataclass(slots=True)
class OneAtATime:
    """Look credentials up under a lock, so parallel calls run a credential command once."""

    inner: AuthProvider
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def credential(self, scheme: AuthScheme) -> Secret | None:
        """Return what the wrapped provider has for ``scheme``."""
        with self._lock:
            return self.inner.credential(scheme)


@dataclass(frozen=True, slots=True)
class OnlyOperation:
    """A call hook that stops a tool from running any operation but its own.

    Access rules rest on what the tool's metadata says about that operation, so a mix-up
    in generated code must fail here instead of reaching the API.
    """

    name: str

    def before(self, operation: Operation, arguments: dict[str, Any]) -> dict[str, Any]:
        """Refuse another operation."""
        if operation.name != self.name:
            raise CodapactError(f"refused: the tool for {self.name} would run {operation.name}")
        return arguments


class Session:
    """Runs tools through the generated handlers with shared settings and credentials."""

    def __init__(
        self,
        runtime: CliRuntime,
        args: argparse.Namespace,
        make_client: Callable[[dict[str, Any]], Any],
        err: TextIO,
        max_chars: int,
    ) -> None:
        """Keep the settings; the first call resolves credentials."""
        self.runtime = runtime
        self.args = args
        self.make_client = make_client
        self.err = err
        self.max_chars = max_chars
        # A model pays for every key it reads, so boilerplate goes unless a person keeps it.
        self.slim = runtime.slim if runtime.slim and runtime._switch(args, "slim", True) else ()
        self._shared: dict[str, Any] | None = None
        self._state: Any = None
        self._lock = threading.Lock()

    def options(self, args: argparse.Namespace, api: Api) -> dict[str, Any]:
        """Return the client options calls share, resolved again when a login changes.

        Without that, a login removed or replaced by ``auth`` would stay in use, and a
        refresh would save the removed one again.
        """
        if getattr(args, "dry_run", False):
            return self.runtime._shared_options(args, self.err)  # differs by call, costs little
        with self._lock:
            state = self.runtime._login_state(self.args, api)
            if self._shared is None or state != self._state:
                self._shared = None  # stays so when the new settings do not resolve
                self._state = state
                options = self.runtime._shared_options(self.args, self.err)
                options["auth"] = OneAtATime(options["auth"])
                self._shared = options
            return self._shared

    def forget(self, options: dict[str, Any] | None) -> None:
        """Drop ``options``: the next call reads the saved login again (after ``auth login``)."""
        with self._lock:
            if self._shared is options:
                self._shared = None

    def run(self, tool: Tool, arguments: Mapping[str, Any]) -> Outcome:
        """Run one tool and return its result, or why it failed, as text."""
        args = self.args
        options = None
        mismatches: list[str] = []
        token = MISMATCHES.set(mismatches)
        try:
            args = tool.namespace(arguments, self.args)
            self.runtime.apply_defaults(args)
            missing = tool.missing(args)
            if missing:
                raise CodapactError(f"missing required arguments: {', '.join(missing)}")
            parse(args.pick or "")  # after the request, a write would look failed
            self.runtime._guard_read_only(args)  # may have been turned on since the start
            options = self.options(args, tool.api)
            try:
                return self._call(tool, args, options)
            except AuthError:
                if not getattr(args, "dry_run", False):
                    raise
                args.placeholders = True  # show where the missing credential would go
                return self._call(tool, args, self.options(args, tool.api))
        except DryRun as dry:
            return Outcome(_json(dry.describe()))
        except CodapactError as error:
            failure = self.runtime.failure(error, args)
            if isinstance(error, GraphQLResponseError):  # its message is the API's text
                failure = replace(failure, message=redact_secrets(failure.message))
            if isinstance(error, CredentialCommandError):
                print(f"{self.runtime.program}: {error}", file=self.err)
                failure = replace(failure, message=error.public)
            if failure.code == EXIT_AUTH and options is not None:
                self.forget(options)
            return Outcome(self._explain(failure), failed=True)
        except Exception as error:  # noqa: BLE001 - one bad call must not end the server
            traceback.print_exception(error, file=self.err)
            return Outcome(f"{tool.name} failed: {type(error).__name__} in the server", True)
        finally:
            MISMATCHES.reset(token)
            self._report(tool, mismatches)

    def _call(self, tool: Tool, args: argparse.Namespace, options: dict[str, Any]) -> Outcome:
        hooks = (*self.runtime._call_hooks(args), OnlyOperation(str(tool.meta.get("operation"))))
        client = self.make_client({**options, "hooks": hooks})
        asked = self._picker(tool, args.pick, items=bool(args.all))
        self.runtime.refuse_picks(asked, hooks, self.slim)
        result = tool.leaf.parser.get_default("handler")(client, args)
        if isinstance(result, bytearray):
            result = bytes(result)
        if isinstance(result, Iterable) and not isinstance(result, dict | list | str | bytes):
            return self._first_items(result, tool, args.pick)
        keep = self._picker(tool, args.pick)
        result = drop_keys(result, self.slim, keep)
        note = ""
        if keep:
            try:
                result = keep.result(result)
                note = keep.left_out()
            except PickError as error:
                if tool.effect == "read":
                    raise
                note = MADE.format(error)
        return Outcome(self._text(result, tool), note=note)

    @staticmethod
    def _picker(tool: Tool, keys: str | None, *, items: bool = False) -> Picker | None:
        return picker(keys, lambda: tool.api, str(tool.meta.get("operation")), items=items)

    def _first_items(self, items: Iterable[Any], tool: Tool, keys: str | None) -> Outcome:
        """Read items until there are no more, or more than can be shown."""
        found: list[str] = []
        size = 1
        partial = False
        keep = self._picker(tool, keys, items=True)
        rows = (drop_keys(item, self.slim, keep) for item in items)
        if keep:
            rows = (keep.item(row) for row in rows)
            rows = keep.settled(rows) if tool.effect == "read" else rows
        for row in rows:
            found.append(_json(row))
            size += len(found[-1]) + 1
            if size > self.max_chars:
                partial = True
                break
        note = ""
        if keep:
            try:
                keep.check()
                note = "" if partial else keep.left_out()
            except PickError as error:
                if tool.effect != "read":
                    note = MADE.format(error)
                elif partial:  # a later item may have the key
                    note = f"In the items read so far: {error}"
                else:
                    raise
        return Outcome(f"[{','.join(found)}]", partial=partial, note=note)

    def _text(self, result: Any, tool: Tool) -> str:
        if result is None:
            return "done; the API returned no content"
        if isinstance(result, WireText) and result.lossy:
            result = result.raw
        if isinstance(result, bytes):
            try:
                return result.decode("utf-8")
            except UnicodeDecodeError:
                built_in = self.runtime.saves_files()
                line = self.command(("--save FILE " if built_in else "-o raw ") + tool.command)
                line += " ..." if built_in else " ... > FILE"
                return (
                    f"the result is a file of {len(result)} bytes, which cannot be shown here; "
                    f"in a terminal: {line}"
                )
        return result if isinstance(result, str) else _json(result)

    def command(self, words: str) -> str:
        """Return the command line a person runs in a terminal."""
        options: list[str] = []
        for name in ("config", "profile", "base_url"):  # which login the server uses
            value = getattr(self.args, name, None)
            if name == "base_url" and value:
                value = "URL"  # it may hold a key anywhere: the person fills in their own
            if value:
                value = os.path.abspath(value) if name == "config" else str(value)
                options += ["--" + name.replace("_", "-"), value]
        run = launch_line(self.runtime.program, self.runtime.distribution, "", options)
        return f"{run} {words}"

    def _explain(self, failure: Failure) -> str:
        lines = [failure.message]
        if failure.kind == "auth" and failure.status != 403:
            lines.append(
                f"To sign in, a person runs in a terminal: {self.command('auth login')} "
                f"(or {self.command('doctor')} to see what is missing). Then call the tool again."
            )
        elif failure.hint:
            typed = f"run {self.runtime.program} "
            lines.append("Hint: " + failure.hint.replace(typed, f"run {self.command('')}"))
        if failure.details is not None:
            lines.append(_error_body(failure.details))
        return "\n".join(lines)

    def _report(self, tool: Tool, mismatches: Sequence[str]) -> None:
        """Log contract mismatches on stderr: the model can use the data without them."""
        lines = [f"response does not match the contract: {m}" for m in mismatches[:MAX_REPORTED]]
        if len(mismatches) > MAX_REPORTED:
            lines.append(f"{len(mismatches) - MAX_REPORTED} more mismatches")
        for line in lines:
            print(f"{self.runtime.program}: warning: {tool.name}: {line}", file=self.err)


def _error_body(details: Any) -> str:
    if isinstance(details, bytes):
        try:
            details = details.decode("utf-8")
        except UnicodeDecodeError:
            return f"(the error body is {len(details)} bytes of binary data)"
        with contextlib.suppress(ValueError):
            details = json.loads(details)
    if isinstance(details, str):
        return str(redact_secrets(details))
    return _json(redact_secrets(details))


def _json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, default=str)


FIND = "find_tools"
CALL_READ = "call_read_tool"
CALL_WRITE = "call_write_tool"


class Catalog:
    """The tools a server lists and how it answers calls to them."""

    def __init__(
        self,
        tools: Sequence[Tool],
        session: Session,
        *,
        access: str,
        search: bool,
        max_chars: int,
    ) -> None:
        """Offer ``tools`` one by one, or with ``search`` through finding and calling tools."""
        self.tools = {tool.name: tool for tool in tools}
        self.session = session
        self.access = access
        self.max_chars = max_chars
        self.index = ToolIndex(tools) if search else None
        self.listed = self._searching() if search else [_listed(tool) for tool in tools]

    def _searching(self) -> list[types.Tool]:
        """Return the tools of search mode; reading and writing keep separate permissions."""
        name = {"type": "string", "description": f"Tool name from {FIND}"}
        arguments = {
            "type": "object",
            "description": f"Arguments that fit the tool's input_schema from {FIND}",
        }
        call = {
            "type": "object",
            "properties": {"name": name, "arguments": arguments},
            "required": ["name"],
            "additionalProperties": False,
        }
        api = self.session.runtime.api_name or self.session.runtime.program
        found = [
            types.Tool(
                name=FIND,
                title="Find tools",
                description=f"Search the {len(self.tools)} {api} tools by what they do. Returns "
                "names, descriptions and input schemas. An exact name returns that tool first.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "What to do, in a few words"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": MAX_FOUND},
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
                annotations=types.ToolAnnotations(read_only_hint=True, open_world_hint=False),
            ),
            types.Tool(
                name=CALL_READ,
                title="Call a tool that reads",
                description=f"Run a {api} tool that only reads, by the name {FIND} returned.",
                input_schema=call,
                annotations=types.ToolAnnotations(read_only_hint=True, open_world_hint=True),
            ),
        ]
        if self.access != "read":
            deletes = self.access == "all"
            does = "changes or deletes" if deletes else "creates or changes"
            found.append(
                types.Tool(
                    name=CALL_WRITE,
                    title="Call a tool that changes data",
                    description=f"Run a {api} tool that {does} data, by the name {FIND} returned.",
                    input_schema=call,
                    annotations=types.ToolAnnotations(
                        read_only_hint=False, destructive_hint=deletes, open_world_hint=True
                    ),
                )
            )
        return found

    def instructions(self) -> str:
        """Tell the model what this server offers and what it leaves out."""
        lines = [str((self.session.runtime.mcp or {}).get("instructions") or "").strip()]
        if self.index is not None:
            paths = [tool.leaf.words[:-1] for tool in self.tools.values()]
            depth = 1 if len({path[:1] for path in paths}) > 1 else 2
            groups = Counter(" ".join(path[:depth]) or "general" for path in paths)
            names = ", ".join(f"{name} ({count})" for name, count in groups.items())
            calls = CALL_READ if self.access == "read" else f"{CALL_READ} or {CALL_WRITE}"
            lines.append(f"Search with {FIND}, then run the tool with {calls}. Areas: {names}.")
        missing = {
            "read": "This server only reads. For tools that change data, a person restarts it "
            "with --access write, or --access all to delete too.",
            "write": "This server does not delete; a person restarts it with --access all to.",
        }.get(self.access)
        if missing:
            lines.append(missing)
        if self.session.slim:
            lines.append(
                "Results leave these keys out unless pick names them: "
                f"{', '.join(self.session.slim)}."
            )
        return "\n".join(line for line in lines if line)

    def call(self, name: str, arguments: Mapping[str, Any]) -> Outcome:
        """Answer one call; runs in a worker thread."""
        if self.index is None:
            tool = self.tools.get(name)
            if tool is None:
                raise MCPError(types.INVALID_PARAMS, f"unknown tool {name!r}")
            return self.session.run(tool, arguments)
        if name == FIND:
            return self._find(arguments)
        if name not in (tool.name for tool in self.listed):
            raise MCPError(types.INVALID_PARAMS, f"unknown tool {name!r}")
        return self._call_found(name, arguments)

    def _call_found(self, caller: str, arguments: Mapping[str, Any]) -> Outcome:
        wanted = str(arguments.get("name") or "")
        inner = arguments.get("arguments", {})
        tool = self.tools.get(wanted)
        if tool is None:
            return Outcome(f"no tool named {wanted!r}; search with {FIND}", failed=True)
        if not isinstance(inner, dict):
            return Outcome("arguments must be an object", failed=True)
        right = CALL_READ if tool.effect == "read" else CALL_WRITE
        if caller != right:
            return Outcome(f"{wanted} needs {right}, not {caller}", failed=True)
        return self.session.run(tool, inner)

    def _find(self, arguments: Mapping[str, Any]) -> Outcome:
        query, limit = arguments.get("query"), arguments.get("limit", 5)
        if not isinstance(query, str) or not isinstance(limit, int) or self.index is None:
            return Outcome("query must be text and limit a whole number", failed=True)
        matches = self.index.find(query, max(1, min(limit, MAX_FOUND)))
        if not matches:
            return Outcome(f"nothing matches {query!r}; try other words")
        found: list[dict[str, Any]] = []
        room = self.max_chars
        for tool in matches:
            entry: dict[str, Any] = {
                "name": tool.name,
                "description": tool.description,
                "effect": tool.effect,
            }
            schema = tool.schema()
            size = len(_json({**entry, "input_schema": schema}))
            if size <= room:
                entry["input_schema"] = schema
            else:
                entry["note"] = (
                    f"schema left out for size: search {tool.name} with limit 1"
                    if len(matches) > 1
                    else "schema larger than this server may send; a person restarts it with a "
                    "higher --max-result-chars"
                )
                size = len(_json(entry))
            room -= size
            found.append(entry)
        return Outcome(_json(found))

    def content(self, outcome: Outcome) -> list[types.ContentBlock]:
        """Return the text blocks of a result, cut to the size limit with a note that says so."""
        blocks: list[types.ContentBlock] = [
            types.TextContent(type="text", text=outcome.text[: self.max_chars])
        ]
        if len(outcome.text) > self.max_chars:
            total = "more" if outcome.partial else str(len(outcome.text))
            note = (
                f"The result was cut: these are the first {self.max_chars} of "
                f"{total} characters. Ask for less: pick only the keys you need, "
                "filter, or read fewer items."
            )
            blocks.append(types.TextContent(type="text", text=note))
        if outcome.note:
            blocks.append(types.TextContent(type="text", text=outcome.note))
        return blocks


def _listed(tool: Tool) -> types.Tool:
    reads = tool.effect == "read"
    return types.Tool(
        name=tool.name,
        title=tool.title,
        description=tool.description,
        input_schema=tool.schema(),
        annotations=types.ToolAnnotations(
            title=tool.title,
            read_only_hint=reads,
            destructive_hint=tool.effect == "destructive",
            open_world_hint=True,
        ),
    )


def build_catalog(
    runtime: CliRuntime,
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    make_client: Callable[[dict[str, Any]], Any],
    api: Api,
    access: str,
    err: TextIO,
) -> Catalog:
    """Build the tools and the session for one server."""
    if args.mcp_max_chars < 1:
        raise CodapactError("--max-result-chars must be at least 1")
    for item in args.supplied:  # defaults may be edited later, so judge them per call
        item.required = True
    settings = runtime._file_settings(getattr(args, "config", None))
    defaults = frozenset(str(name).replace("-", "_") for name in settings.get("defaults", {}))
    tools = offered(build_tools(parser, api, defaults), access)
    mode = args.mcp_tools or str((runtime.mcp or {}).get("tools") or "auto")
    search = mode == "search" or (mode == "auto" and len(tools) > DIRECT_TOOLS)
    session = Session(runtime, args, make_client, err, args.mcp_max_chars)
    return Catalog(tools, session, access=access, search=search, max_chars=args.mcp_max_chars)


def build_server(catalog: Catalog) -> Server[Any]:
    """Connect a catalog to the MCP SDK, which speaks the protocol."""
    runtime = catalog.session.runtime
    limiter = anyio.CapacityLimiter(MAX_PARALLEL)

    async def list_tools(_context: Any, _params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=catalog.listed)

    async def call_tool(_context: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        run = partial(catalog.call, params.name, params.arguments or {})
        outcome = await anyio.to_thread.run_sync(run, limiter=limiter)
        return types.CallToolResult(content=catalog.content(outcome), is_error=outcome.failed)

    return Server(
        runtime.program,
        version=runtime.program_version,
        title=runtime.api_name or None,
        instructions=catalog.instructions() or None,
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )


def serve(
    runtime: CliRuntime,
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    make_client: Callable[[dict[str, Any]], Any],
    api: Api,
    access: str,
    err: TextIO,
) -> None:
    """Serve on stdin and stdout until the client closes them."""
    with contextlib.redirect_stdout(err):  # the SDK keeps stdout clean only once it serves
        catalog = build_catalog(
            replace(runtime, unattended=True), args, parser, make_client, api, access, err
        )

    async def main() -> None:
        server = build_server(catalog)
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())

    if sys.stdin.isatty() and sys.stdout.isatty():
        print(
            f"{runtime.program}: serving MCP on this terminal; an MCP client normally runs this "
            f"(see {runtime.program} mcp config --help). Ctrl-C stops it.",
            file=err,
        )
    anyio.run(main)


__all__ = ["Catalog", "Outcome", "Session", "build_catalog", "build_server", "serve"]
