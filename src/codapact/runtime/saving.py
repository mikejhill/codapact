"""Save a command's result to a new file (``--save FILE``).

Shell redirection is not enough for files: Windows PowerShell 5.1 re-encodes what a program
prints. Writing the file here keeps every byte, and an existing file is never replaced.
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path

from codapact.core.errors import CodapactError

__all__ = ["SAVE_DEST", "check_destination", "is_text", "write_new"]

SAVE_DEST = "codapact_save_file"
"""Where argparse keeps ``--save``: a name no extension's own option ends up with."""


def check_destination(name: str) -> Path:
    """Return the path to save to; refuse, before any request, one that cannot be created.

    The file is created and removed again, which finds what only the file system knows: a
    name it does not take, or a folder that may not be written to.
    """
    path = Path(name)
    if name in ("", "-"):
        raise CodapactError("--save needs a file name; -o raw writes to stdout")
    if name.endswith(tuple(s for s in (os.sep, os.altsep) if s)):
        raise CodapactError(f"--save: {name} names a folder, not a file")
    # Windows only: a device, or "a.txt:b", which hides the data inside the file a.txt.
    reserved = getattr(os.path, "isreserved", None)
    if reserved is not None and reserved(name):
        raise CodapactError(f"--save: {name} is not a valid file name")
    if os.path.lexists(path):
        raise CodapactError(f"--save: {name} already exists; choose a new file name")
    if not path.parent.is_dir():
        raise CodapactError(f"--save: there is no folder {path.parent}")
    write_new(path, b"")
    try:
        path.unlink()
    except OSError as error:
        raise CodapactError(
            f"--save: {path} was created as a test and cannot be removed: {error.strerror}"
        ) from None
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
