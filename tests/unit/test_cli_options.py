"""Parser shape of generated CLIs: global options, built-in commands, and per-command flags."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import pytest

from codapact.runtime.cli import CliRuntime, integer, number

SUPPRESS = argparse.SUPPRESS


def runtime() -> CliRuntime:
    return CliRuntime("acme", "ACME", {}, version="1.2.3", api_name="Acme", api_version="2")


def shape(parser: argparse.ArgumentParser) -> dict[tuple[str, ...], tuple[Any, ...]]:
    return {
        tuple(a.option_strings) or (a.dest,): (
            a.dest,
            a.help,
            a.metavar,
            a.choices,
            a.default,
            a.nargs,
            a.type,
            type(a).__name__,
        )
        for a in parser._actions
        if a.dest != "help"
    }


def subparsers(parser: argparse.ArgumentParser) -> argparse._SubParsersAction[Any]:
    return next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))


GLOBALS = {
    ("--output", "-o"): (
        "output",
        "output format (default: json; env ACME_OUTPUT)",
        None,
        ("json", "jsonl", "yaml", "table", "raw"),
        SUPPRESS,
        None,
        None,
        "_StoreAction",
    ),
    ("--extract",): (
        "extract",
        "print only this part of the result, e.g. items[].name ([].name with --all)",
        "PATH",
        None,
        SUPPRESS,
        None,
        None,
        "_StoreAction",
    ),
    ("--pick",): (
        "pick",
        "keep only these keys of each result object, e.g. number,title,user.login",
        "KEYS",
        None,
        SUPPRESS,
        None,
        None,
        "_StoreAction",
    ),
    ("--dry-run",): (
        "dry_run",
        "print the HTTP request instead of sending it (credentials masked)",
        None,
        None,
        SUPPRESS,
        0,
        None,
        "_StoreTrueAction",
    ),
    ("--verbose", "-v"): (
        "verbose",
        "log each HTTP request and response status to stderr",
        None,
        None,
        SUPPRESS,
        0,
        None,
        "_StoreTrueAction",
    ),
    ("--error-format",): (
        "error_format",
        "errors on stderr as text (default) or one JSON object (env ACME_ERROR_FORMAT)",
        None,
        ("text", "json"),
        SUPPRESS,
        None,
        None,
        "_StoreAction",
    ),
    ("--base-url",): (
        "base_url",
        "API base URL (env ACME_BASE_URL)",
        None,
        None,
        SUPPRESS,
        None,
        None,
        "_StoreAction",
    ),
    ("--timeout",): (
        "timeout",
        "request timeout in seconds (env ACME_TIMEOUT)",
        None,
        None,
        SUPPRESS,
        None,
        number,
        "_StoreAction",
    ),
    ("--profile",): (
        "profile",
        "saved-login profile to use (env ACME_PROFILE; default: auth use)",
        "NAME",
        None,
        SUPPRESS,
        None,
        None,
        "_StoreAction",
    ),
    ("--config",): (
        "config",
        "settings file (default: XDG dir)",
        "FILE",
        None,
        SUPPRESS,
        None,
        None,
        "_StoreAction",
    ),
    ("--read-only",): (
        "read_only",
        "refuse every command that changes data (env ACME_READ_ONLY)",
        None,
        None,
        SUPPRESS,
        0,
        None,
        "_StoreTrueAction",
    ),
    ("--allow-private",): (
        "allow_private",
        "allow plain HTTP and private addresses, on any server (env ACME_ALLOW_PRIVATE)",
        None,
        None,
        SUPPRESS,
        0,
        None,
        "_StoreTrueAction",
    ),
    ("--insecure",): (
        "insecure",
        "skip certificate validation, so anyone on the network path can pose as the server "
        "(env ACME_INSECURE)",
        None,
        None,
        SUPPRESS,
        0,
        None,
        "_StoreTrueAction",
    ),
    ("--response-validation",): (
        "response_validation",
        "on a response that breaks the contract: fail, warn (default), or ignore",
        None,
        ("strict", "warn", "off"),
        SUPPRESS,
        None,
        None,
        "_StoreAction",
    ),
    ("--save",): (
        "codapact_save_file",
        "write the result to this new file instead of printing it; the way to "
        "download a file (an existing file is never replaced)",
        "FILE",
        None,
        SUPPRESS,
        None,
        None,
        "_StoreAction",
    ),
}


def hidden(
    expected: dict[tuple[str, ...], tuple[Any, ...]],
) -> dict[tuple[str, ...], tuple[Any, ...]]:
    return {key: (value[0], SUPPRESS, *value[2:]) for key, value in expected.items()}


def test_global_options_shape() -> None:
    parser = argparse.ArgumentParser(prog="acme")
    runtime().add_global_options(parser)
    assert shape(parser) == GLOBALS
    group = next(g for g in parser._action_groups if g.title == "global options")
    assert [a.dest for a in group._group_actions] == [value[0] for value in GLOBALS.values()]
    assert parser.parse_args([]) == argparse.Namespace()
    parsed = parser.parse_args(["-o", "table", "-v", "--dry-run", "--timeout", "2.5"])
    assert vars(parsed) == {"output": "table", "verbose": True, "dry_run": True, "timeout": 2.5}
    quiet = argparse.ArgumentParser(prog="acme")
    runtime().add_global_options(quiet, hidden=True)
    assert shape(quiet) == hidden(GLOBALS)


def shadowing_parser() -> argparse.ArgumentParser:
    """Root parser with one command whose API parameters take ``--extract`` and ``--config``."""
    rt = runtime()
    parser = rt.parser()
    common = argparse.ArgumentParser(add_help=False)
    rt.add_global_options(common, hidden=True, shadow=("config", "extract"))
    commands: Any = parser.add_subparsers(dest="command")
    find = commands.add_parser("find", parents=[common])
    find.add_argument("--extract", dest="p_extract")
    find.add_argument("--config", dest="p_config")
    find.set_defaults(handler=print, meta={"shadows": ["config", "extract"]})
    return parser


def test_api_parameter_shadows_global_option_on_its_command() -> None:
    parser = shadowing_parser()
    parsed = vars(parser.parse_args(["find", "--extract", "bob"]))
    assert parsed == {
        "command": "find",
        "p_extract": "bob",
        "p_config": None,
        "handler": print,
        "meta": {"shadows": ["config", "extract"]},
    }
    before = vars(parser.parse_args(["--extract", "a.b", "find", "--extract", "bob"]))
    assert before["extract"] == "a.b" and before["p_extract"] == "bob"
    short = vars(parser.parse_args(["find", "--extract", "bob", "-o", "table"]))
    assert short["output"] == "table" and "extract" not in short
    assert vars(parser.parse_args(["--timeout", "3", "find"]))["timeout"] == 3


def test_pre_scan_ignores_a_shadowed_config_flag() -> None:
    parser = shadowing_parser()
    scan = runtime()._pre_scan
    assert scan(["find", "--config", "x"], parser).config is None
    assert scan(["--config", "s.json", "find", "--config", "x"], parser).config == "s.json"
    assert scan(["--config=s.json", "find"], parser).config == "s.json"
    assert scan(["--error-format", "json", "find"], parser).error_format == "json"
    assert scan(["--timeout", "--error-format", "json", "find"], parser).error_format == "json"
    assert scan(["--prof", "p", "find", "--conf", "x"], parser).config is None
    assert scan(["--prof", "find", "--conf", "s.json", "find"], parser).config == "s.json"
    assert scan(["--p", "find", "--config", "x"], parser).config is None  # ambiguous: no value
    assert scan(["-vo", "find", "--config", "s.json", "find"], parser).config == "s.json"
    assert scan(["-ofind", "--config", "s.json", "find"], parser).config == "s.json"
    assert scan(["-vv", "find", "--config", "x"], parser).config is None
    assert scan(["-vq", "find", "--config", "x"], parser).config is None
    exact = argparse.ArgumentParser(allow_abbrev=False)
    runtime().add_global_options(exact)
    assert scan(["--conf", "s.json"], exact).config is None
    assert scan(["find", "--config", "s.json"]).config == "s.json"  # no parser: naive
    assert scan(["--", "--config", "s.json"]).config is None


def test_command_epilog_names_shadowed_globals() -> None:
    text = runtime().command_epilog(["acme find --extract bob"], ("extract",))
    text = " ".join(text.split())  # where a line breaks does not matter here
    assert "--extract is an API parameter of this command" in " ".join(text.split())
    assert "give the global option before the" in text and "command name." in " ".join(text.split())
    assert "are API parameters" in runtime().command_epilog([], ("config", "extract"))


def test_builtin_commands_shape() -> None:
    parser = argparse.ArgumentParser(prog="acme")
    commands = parser.add_subparsers(dest="command")
    runtime().add_builtins(commands)
    assert {c.dest: c.help for c in commands._choices_actions} == {
        "describe": "describe commands as JSON: arguments, types, flags (for agents and scripts)",
        "doctor": "check settings, credentials, connectivity, and that the login works",
        "completion": "print a shell completion script",
        "auth": "sign in, sign out, and inspect credentials",
        "trust": "list, add or remove servers you accepted (certificate, private address)",
    }
    describe = commands.choices["describe"]
    assert describe.description == (
        "Print a machine-readable description of every command, or of the commands and groups "
        "named: tasks add projects list describes both."
    )
    assert shape(describe) == {
        ("words",): (
            "words",
            "commands or groups, e.g. pets list, or several: pets list pets get",
            "COMMAND",
            None,
            None,
            "*",
            None,
            "_StoreAction",
        ),
        ("--brief",): (
            "brief",
            "only command names, summaries, and usage lines",
            None,
            None,
            False,
            0,
            None,
            "_StoreTrueAction",
        ),
        ("--schemas",): (
            "schemas",
            "include JSON argument and output JSON Schemas for every command "
            "(a command named in full always has its argument schemas)",
            None,
            None,
            False,
            0,
            None,
            "_StoreTrueAction",
        ),
        **hidden(GLOBALS),
    }
    doctor = commands.choices["doctor"]
    assert (doctor.description or "").startswith(
        "Diagnose configuration problems and make one signed-in call"
    )
    assert shape(doctor) == {
        ("--offline",): (
            "offline",
            "skip the network and login checks",
            None,
            None,
            False,
            0,
            None,
            "_StoreTrueAction",
        ),
        **hidden(GLOBALS),
    }
    completion = commands.choices["completion"]
    assert (
        completion.description
        == 'Print a completion script. Example: eval "$(acme completion bash)"'
    )
    assert shape(completion) == {
        ("shell",): (
            "shell",
            None,
            None,
            ("bash", "zsh", "fish", "powershell"),
            None,
            None,
            None,
            "_StoreAction",
        )
    }
    auth_login = subparsers(commands.choices["auth"]).choices["login"]
    assert {k: v for k, v in shape(auth_login).items() if k in GLOBALS} == hidden(GLOBALS)
    for name in ("describe", "doctor", "completion"):
        assert commands.choices[name].get_default("builtin") == name


@pytest.mark.parametrize("taken", ["describe", "doctor", "completion", "auth", "trust"])
def test_builtins_yield_to_api_commands(taken: str) -> None:
    parser = argparse.ArgumentParser(prog="acme")
    commands = parser.add_subparsers(dest="command")
    mine = commands.add_parser(taken)
    runtime().add_builtins(commands)
    assert commands.choices[taken] is mine
    assert set(commands.choices) == {"describe", "doctor", "completion", "auth", "trust"}
    assert mine.get_default("builtin") is None


def test_confirm_and_paging_options() -> None:
    parser = argparse.ArgumentParser(prog="acme")
    rt = runtime()
    rt.add_confirm_option(parser)
    rt.add_paging_options(parser)
    assert shape(parser) == {
        ("--yes", "-y"): (
            "yes",
            "do not ask for confirmation",
            None,
            None,
            False,
            0,
            None,
            "_StoreTrueAction",
        ),
        ("--all",): ("all", "fetch every page", None, None, False, 0, None, "_StoreTrueAction"),
        ("--max-items",): (
            "max_items",
            "stop after N items with --all",
            None,
            None,
            None,
            None,
            integer,
            "_StoreAction",
        ),
    }


GLOBAL_HELP = (
    "global options (details: acme --help):\n"
    "  -o/--output {json,jsonl,yaml,table,raw}, --extract PATH, --pick KEYS,\n"
    "  --dry-run, -v/--verbose, --error-format {text,json}, --base-url URL,\n"
    "  --timeout SECONDS, --profile NAME, --config FILE, --allow-private,\n"
    "  --insecure, --response-validation {strict,warn,off}, --save FILE"
)


def test_global_help_and_command_epilog() -> None:
    rt = runtime()
    assert rt.global_help() == GLOBAL_HELP
    assert rt.command_epilog([]) == GLOBAL_HELP
    assert rt.command_epilog(["acme a", "acme b"]) == (
        "examples:\n  acme a\n  acme b\n\n" + GLOBAL_HELP
    )


def test_shadowed_globals_in_describe() -> None:
    from codapact.runtime import cli_tools

    parser = shadowing_parser()
    found = cli_tools.describe(parser, ["find"], {})
    assert isinstance(found, dict)
    assert found["shadowed_globals"] == ["--config", "--extract"]
    assert cli_tools.complete(parser, ["find", "--ext"]) == ["--extract"]


def test_generated_cli_lets_api_parameters_shadow_globals(
    tmp_path: Path,
) -> None:
    from tests.support import EXAMPLES, generate_contract, import_generated

    rename = {"rename": {"params": {"list_pets.limit": "extract", "list_pets.status": "config"}}}
    generate_contract(
        EXAMPLES / "petstore" / "openapi.yaml",
        tmp_path,
        package="shadow_pets",
        shape=[rename],
        targets=("python", "python-cli"),
    )
    source = (tmp_path / "python/src/shadow_pets/cli.py").read_text(encoding="utf-8")
    assert "shadow=('config', 'extract')" in source and "'shadows': ['config', 'extract']" in source
    _, cli = import_generated(tmp_path / "python" / "src", "shadow_pets")
    parser = cli.build_parser()
    words = ["--extract", "[0]", "list-pets", "--extract", "5", "--config", "sold"]
    args = cli.RUNTIME.parse(parser, words)
    assert (args.extract, args.p_extract, args.p_config) == ("[0]", 5, ["sold"])


def test_preview_example_puts_a_shadowed_dry_run_before_the_command() -> None:
    from codapact.commands.model import Command
    from codapact.core.naming import Name
    from codapact.targets.python.cli import command_examples

    command = Command(Name.parse("create"), (Name.parse("create"),), (), shadows=("dry-run",))
    assert command_examples("acme", ("create",), command) == [
        "acme create",
        "acme --dry-run create",
    ]
    plain = Command(Name.parse("create"), (Name.parse("create"),), ())
    assert command_examples("acme", ("create",), plain)[1] == "acme create --dry-run"
