"""Wrapping text to the terminal a person reads it on."""

from __future__ import annotations

import io
import os
from typing import override

import pytest

from codapact.core.errors import PrivateAddressError
from codapact.runtime.cli import CliRuntime
from codapact.runtime.terminal import columns, wrap


class Screen(io.StringIO):
    """A terminal on file descriptor 99."""

    @override
    def fileno(self) -> int:
        return 99


def sized(monkeypatch: pytest.MonkeyPatch, width: int) -> None:
    def size(fd: int) -> os.terminal_size:
        if fd != 99:  # where shutil looks
            raise OSError
        return os.terminal_size((width, 24))

    monkeypatch.setattr("codapact.runtime.terminal.os.get_terminal_size", size)


def test_the_stream_itself_is_measured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COLUMNS", "55")
    assert columns(io.StringIO()) == 55
    sized(monkeypatch, 132)
    assert columns(Screen()) == 132
    sized(monkeypatch, 0)  # some consoles report no size
    assert columns(Screen()) == 55


def test_the_answers_never_stand_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    for width in range(41, 70):
        sized(monkeypatch, width)
        asked = wrap("Save the password so a session renews without a window? [y/N]:", Screen())
        assert asked.split("\n")[-1].endswith("window? [y/N]:")


def test_lines_break_between_words_only(monkeypatch: pytest.MonkeyPatch) -> None:
    sized(monkeypatch, 50)
    url = "https://" + "long-name." * 8 + "example"
    text = wrap(f"{'word ' * 20}{url} end\n  {'AB:' * 30}", Screen())
    lines = text.split("\n")
    assert url in lines and lines[-1] == "  " + "AB:" * 30
    assert all(len(line) < 50 for line in lines if line not in (url, lines[-1]))
    assert wrap("  1. key: " + "word " * 12, Screen(), hanging=" " * 7).split("\n")[1][:8] == (
        " " * 7 + "w"
    )


@pytest.mark.parametrize(("width", "lines"), [(250, 3), (80, 4)])
def test_server_questions_fill_the_terminal(
    monkeypatch: pytest.MonkeyPatch, width: int, lines: int
) -> None:
    class Person(io.StringIO):
        @override
        def isatty(self) -> bool:
            return True

    sized(monkeypatch, width)
    screen = Screen()
    monkeypatch.setattr("sys.stderr", screen)
    monkeypatch.setattr("sys.stdin", Person("y\n"))
    server = "https://home.example.com:29296"
    problem = PrivateAddressError("private", server, ("192.168.3.10",), plaintext=False)
    assert CliRuntime("codapact-acme", "ACME", {})._ask_private(problem)
    shown = screen.getvalue().split("\n")
    assert len(shown) == lines and shown[-1] == "Connect to this server? [y/N] "
