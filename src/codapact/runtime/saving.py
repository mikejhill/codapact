"""Save a command's result to a new file (``--save FILE``).

Shell redirection is not enough for files: Windows PowerShell 5.1 re-encodes what a program
prints. Writing the file here keeps every byte, and an existing file is never replaced.
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path

from codapact.core.errors import CodapactError

__all__ = ["check_destination", "is_text", "write_new"]


def check_destination(name: str) -> Path:
    """Return the path to save to; refuse, before any request, one that cannot be created."""
    path = Path(name)
    if name in ("", "-"):
        raise CodapactError("--save needs a file name; -o raw writes to stdout")
    if os.path.lexists(path):
        raise CodapactError(f"--save: {name} already exists; choose a new file name")
    if not path.parent.is_dir():
        raise CodapactError(f"--save: there is no folder {path.parent}")
    return path


def write_new(path: Path, data: bytes) -> None:
    """Write ``data`` to a file that must not exist yet; leave nothing behind on failure."""
    try:
        file = path.open("xb")
    except FileExistsError:
        raise CodapactError(f"--save: {path} already exists; choose a new file name") from None
    except OSError as error:
        raise CodapactError(f"--save: cannot create {path}: {error.strerror}") from None
    try:
        with file:
            file.write(data)
    except BaseException as error:
        with contextlib.suppress(OSError):
            path.unlink()
        if isinstance(error, OSError):
            raise CodapactError(f"--save: cannot write {path}: {error.strerror}") from None
        raise


def is_text(data: bytes) -> bool:
    """Whether printing ``data`` as UTF-8 text loses nothing."""
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True
