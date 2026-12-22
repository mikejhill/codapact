"""Naming, searching, access rules and client setup of MCP tools."""

from __future__ import annotations

import argparse
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from codapact.core.errors import CodapactError, ConfigError
from codapact.pipeline.config import ProjectConfig
from codapact.pipeline.pipeline import _mcp_option
from codapact.runtime import mcp_tools
from codapact.runtime.mcp_tools import ToolIndex, allowed_access, client_config, tool_names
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


def test_config_repeats_the_chosen_options() -> None:
    args = argparse.Namespace(
        client="claude-code", access=None, tools=None, persona="agile", base_url=None
    )
    line = client_config("acme", "codapact-acme", args)
    assert line.endswith(
        'uvx --from "codapact-acme[mcp]" acme mcp serve --tools all --persona agile\n'
    )
    args.config = "C:\\My Files\\acme.json"
    assert '--config "C:\\My Files\\acme.json"' in client_config("acme", "", args)
    args.config = 'a"b'
    with pytest.raises(CodapactError, match="by hand"):
        client_config("acme", "", args)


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
