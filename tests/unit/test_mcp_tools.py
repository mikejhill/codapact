"""Naming, searching, access rules and client setup of MCP tools."""

from __future__ import annotations

import argparse
import json
import os
import tomllib
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from codapact.core.errors import CodapactError, ConfigError
from codapact.pipeline.config import ProjectConfig
from codapact.pipeline.pipeline import _mcp_option
from codapact.runtime import mcp_tools
from codapact.runtime.mcp_tools import (
    ToolIndex,
    allowed_access,
    client_config,
    launch,
    launch_line,
    passed_on,
    tool_names,
)
from tests.support import EXAMPLES

pytestmark = pytest.mark.unit


def test_names_are_short_unique_and_stable() -> None:
    long = (
        "jira",
        "issue-type-screen-schemes",
        "get-issue-type-screen-scheme-project-associations",
    )
    commands = [("pets", "list"), long, ("a-b", "c"), ("a", "b-c")]
    names = tool_names(commands)
    assert names[0] == "pets_list"
    assert all(len(n) <= mcp_tools.MAX_NAME for n in names) and len(set(names)) == 4
    assert names[1].startswith("jira_issue_type_screen") and tool_names([long]) == [names[1]]
    assert names[2].startswith("a_b_c_") and names[3].startswith("a_b_c_")


def test_access_follows_flag_default_and_read_only_mode() -> None:
    assert allowed_access(None, "write", False) == "write"
    assert allowed_access("all", "read", False) == "all"
    assert allowed_access(None, "write", True) == "read"
    with pytest.raises(CodapactError):
        allowed_access("all", "read", True)


def _tool(command: str, title: str, *arguments: str) -> Any:
    return SimpleNamespace(
        name=command.replace(" ", "_").replace("-", "_"),
        command=command,
        title=title,
        description=title,
        sources=lambda: dict.fromkeys(arguments, ""),
    )


def test_search_ranks_what_the_words_name() -> None:
    index = ToolIndex(
        [
            _tool("issues create-issue", "Create an issue", "summary"),
            _tool("issues get-issue", "Get an issue", "issue_id"),
            _tool("categories list", "List categories"),
            _tool("comments add", "Add a comment to an issue", "issue_id", "body"),
        ]
    )
    assert index.find("create issues", 1)[0].name == "issues_create_issue"
    assert index.find("comment on an issue", 1)[0].name == "comments_add"
    assert index.find("category", 5)[0].name == "categories_list"
    assert index.find("issues_get_issue", 1)[0].name == "issues_get_issue"
    assert index.find("the", 5) == []


def test_shell_setups_quote_for_every_shell() -> None:
    def config(client: str, *words: str) -> str:
        return client_config("acme", "codapact-acme", client, None, words)

    assert config("claude-code", "--persona", "agile").endswith(
        'uvx --from "codapact-acme[mcp]" acme mcp serve --tools all --persona agile\n'
    )
    path = "C:\\work\\a (1)\\Zoë.json"
    assert f'--config "{path}"' in config("copilot", "--config", path)
    for word in ('a"b', "50%", "\\\\server\\share", "C:\\dir name\\"):
        with pytest.raises(CodapactError, match="by hand"):
            config("claude-code", "--config", word)
        assert tomllib.loads(config("codex", word))["mcp_servers"]["acme"]["args"][-1] == word
        assert json.loads(config("cursor", word))["mcpServers"]["acme"]["args"][-1] == word


def test_global_options_are_passed_on_as_typed() -> None:
    parser = argparse.ArgumentParser()
    keep = argparse.SUPPRESS
    parser.add_argument("--read-only", action="store_true", default=keep)
    parser.add_argument("-c", "--config", default=keep)
    parser.add_argument("--color", action=argparse.BooleanOptionalAction, default=keep)
    parser.add_argument("--tag", action="append", default=keep)
    parser.add_argument("--size", nargs=2, default=keep)
    parser.add_argument("--offset", default=keep)
    parser.add_argument("--unused", default=3)
    parser.add_argument("--error-format", default=keep)
    parser.add_argument("--tools", dest="mcp_tools")
    typed = ["--read-only", "--config", os.path.abspath("a.json"), "--no-color"]
    typed += ["--tag", "x", "--tag", "y", "--size", "1", "2", "--offset=-3"]
    args = parser.parse_args([*typed, "--error-format", "json", "--tools", "all"])
    assert passed_on(parser, args) == typed
    args = parser.parse_args(["-c", "a.json", "--color"])
    assert passed_on(parser, args) == ["--config", os.path.abspath("a.json"), "--color"]


@pytest.mark.parametrize(
    ("record", "source"),
    [
        (None, None),
        ({"url": "file:///src/acme", "dir_info": {}}, "file:///src/acme"),
        (
            {
                "url": "https://example.com/acme",
                "vcs_info": {"vcs": "git", "requested_revision": "main", "commit_id": "ab"},
                "subdirectory": "gen/python",
            },
            "git+https://example.com/acme@main#subdirectory=gen/python",
        ),
        (
            {"url": "https://example.com/acme", "vcs_info": {"vcs": "git", "commit_id": "ab"}},
            "git+https://example.com/acme",
        ),
    ],
)
def test_setup_runs_the_copy_that_printed_it(
    monkeypatch: pytest.MonkeyPatch, record: Any, source: str | None
) -> None:
    def distribution(_name: str) -> Any:
        return SimpleNamespace(read_text=lambda _file: json.dumps(record) if record else None)

    monkeypatch.setattr(mcp_tools.importlib.metadata, "distribution", distribution)
    wanted = "acme[mcp]" + (f" @ {source}" if source else "")
    assert launch("acme", "acme") == ["uvx", "--from", wanted, "acme"]
    plain = f'uvx --from "acme @ {source}" acme' if source else "uvx acme"
    assert launch_line("acme", "", "") == plain
    assert launch("acme", "codapact-acme", "")[2].startswith("codapact-acme")


@pytest.mark.parametrize(
    "value", [1, {"port": 1}, {"access": "x"}, {"tools": 1}, {"instructions": 1}]
)
def test_bad_cli_mcp_settings_are_refused(value: Any) -> None:
    config = ProjectConfig.load(Path(EXAMPLES / "petstore" / "codapact.yaml"))
    with pytest.raises(ConfigError, match="cli.mcp"):
        _mcp_option(replace(config, cli={"mcp": value}))


def test_cli_mcp_settings_reach_the_runtime() -> None:
    config = ProjectConfig.load(Path(EXAMPLES / "petstore" / "codapact.yaml"))
    settings = {"access": "write", "instructions": "Amounts are in cents.\n"}
    assert _mcp_option(replace(config, cli={"mcp": settings})) == {
        "access": "write",
        "instructions": "Amounts are in cents.",
    }
