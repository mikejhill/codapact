"""Text for a person at a terminal, wrapped to the width their terminal really has."""

from __future__ import annotations

import os
import re
import shutil
import textwrap
from typing import TextIO

_ANSWERS = re.compile(r" (?=\[(?:y/N|Y/n)\])")


def columns(stream: TextIO) -> int:
    """Return the width of the terminal ``stream`` writes to.

    Standard output is often piped while questions go to stderr, so ``stream`` itself is
    measured; ``COLUMNS``, else 80, is for a stream that has no size.
    """
    try:
        found = os.get_terminal_size(stream.fileno()).columns
    except (AttributeError, OSError, ValueError):  # replaced, closed, or no terminal
        found = 0
    return found or shutil.get_terminal_size((80, 24)).columns


def wrap(text: str, stream: TextIO, *, hanging: str = "") -> str:
    """Wrap each line of ``text`` between words; later lines start with ``hanging``.

    An indented line, such as a fingerprint, stays whole, and so does a URL. ``[y/N]``
    stays with the word before it. The last column stays free: some terminals start a new
    line once it is filled.
    """
    text = _ANSWERS.sub("\N{NO-BREAK SPACE}", text)
    width = max(40, columns(stream) - 1)
    return "\n".join(
        line
        if line.startswith(" ") and not hanging
        else textwrap.fill(
            line,
            width=width,
            subsequent_indent=hanging,
            break_long_words=False,
            break_on_hyphens=False,
        )
        for line in text.split("\n")
    ).replace("\N{NO-BREAK SPACE}", " ")


__all__ = ["columns", "wrap"]
