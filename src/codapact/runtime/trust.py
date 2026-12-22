"""Server certificates trusted by fingerprint: accepted by a person, or named in code.

A CLI keeps the certificates a person accepted in
``$XDG_CONFIG_HOME/<program>/known_servers.json``, one per server (``host:port``)::

    {"servers": {"nas.lan:8443": {"sha256": "5d41…", "accepted": "2026-12-22"}}}

They apply to that program only and never reach the operating system's trust store. A
fingerprint is not secret. A library never reads this file: its caller passes
``server_fingerprints``.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from collections.abc import Callable, Generator, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from codapact.core.certificates import UntrustedCertificateError, origin, parse_fingerprint
from codapact.core.errors import ConfigError
from codapact.core.net import validate_url
from codapact.runtime.errors import AuthError
from codapact.runtime.locking import locked


def parse_origin(text: str) -> str:
    """Read ``HOST``, ``HOST:PORT`` or ``https://HOST[:PORT]`` as ``host:port``.

    The port defaults to 443.
    """
    stripped = text.strip()
    url = stripped if "://" in stripped else "https://" + stripped
    try:
        parts = validate_url(url)
    except ConfigError:
        parts = None
    if parts is None or parts.scheme != "https" or parts.path not in ("", "/") or parts.query:
        raise ConfigError(f"{text!r} is not a server; write HOST, HOST:PORT or https://HOST:PORT")
    return origin(parts.hostname or "", parts.port or 443)


class PinnedServers:
    """Fingerprints the caller of a library names; nothing is asked or saved."""

    def __init__(self, fingerprints: Mapping[str, str]) -> None:
        """Read ``{"host:port": fingerprint}``."""
        self._servers = {
            parse_origin(server): parse_fingerprint(value) for server, value in fingerprints.items()
        }

    def accepted(self, origin: str) -> str | None:
        """Return the fingerprint named for ``origin``."""
        return self._servers.get(origin)

    def offer(self, problem: UntrustedCertificateError) -> bool:
        """Accept nothing: a library does not prompt."""
        return False


@dataclass(frozen=True, slots=True)
class KnownServer:
    """One accepted certificate."""

    sha256: str
    accepted: str
    """The date it was accepted; empty for an entry written by hand without one."""


def _accepted_today(sha256: str) -> KnownServer:
    return KnownServer(sha256, datetime.now(UTC).date().isoformat())


def _without_repeats[T](pairs: Iterable[tuple[str, T]]) -> dict[str, T]:
    """Build a dict, refusing a repeated key: which of its values counts is unclear."""
    found: dict[str, T] = {}
    for key, value in pairs:
        if key in found:
            raise ValueError(f"{key!r} appears twice")
        found[key] = value
    return found


@dataclass(slots=True)
class KnownServers:
    """The certificates accepted for one program, kept in a small JSON file."""

    path: Path | None
    """``None`` keeps them in memory only."""
    ask: Callable[[UntrustedCertificateError], bool] | None = None
    """Ask a person whether to accept a certificate; ``None`` when nobody can answer."""
    _memory: dict[str, KnownServer] = field(default_factory=dict)
    _declined: set[tuple[str, str]] = field(default_factory=set)

    def all(self) -> dict[str, KnownServer]:
        """Return every accepted server.

        A damaged file is an error, not an empty list: a changed certificate would
        otherwise look like the first contact with a new server.
        """
        if self.path is None:
            return dict(self._memory)
        try:
            text = self.path.read_text(encoding="utf-8")
            data = json.loads(text, object_pairs_hook=_without_repeats)
            return _without_repeats(
                (
                    parse_origin(name),  # a person may have written it another way
                    KnownServer(parse_fingerprint(entry["sha256"]), str(entry.get("accepted", ""))),
                )
                for name, entry in data["servers"].items()
            )
        except FileNotFoundError:
            return {}
        except OSError as error:
            raise ConfigError(f"cannot read {self.path}: {error.strerror}") from None
        except (AttributeError, ConfigError, KeyError, TypeError, ValueError):
            raise ConfigError(
                f"{self.path} is damaged; correct it, or delete it to accept each server again"
            ) from None

    def accepted(self, origin: str) -> str | None:
        """Return the fingerprint accepted for ``origin``."""
        known = self.all().get(origin)
        return known.sha256 if known else None

    def offer(self, problem: UntrustedCertificateError) -> bool:
        """Ask once per run about an unknown certificate, and save it when accepted.

        Another command may have accepted a certificate for this server during the question.
        That one stays: the caller checks again and finds that the two differ.
        """
        key = (problem.origin, problem.fingerprint)
        if self.ask is None or key in self._declined:
            return False
        if not self.ask(problem):
            self._declined.add(key)
            return False
        with self._changing() as servers:
            servers.setdefault(problem.origin, _accepted_today(problem.fingerprint))
        return True

    def add(self, origin: str, sha256: str) -> str | None:
        """Trust ``sha256`` for ``origin``; return the fingerprint it replaces, if any."""
        with self._changing() as servers:
            before = servers.get(origin)
            servers[origin] = _accepted_today(sha256)
        return before.sha256 if before else None

    def remove(self, origin: str) -> str | None:
        """Forget ``origin``; return the fingerprint that was accepted, if any."""
        with self._changing() as servers:
            before = servers.pop(origin, None)
        return before.sha256 if before else None

    @contextlib.contextmanager
    def _changing(self) -> Generator[dict[str, KnownServer]]:
        """Read, change and write the file under a lock shared with other processes."""
        if self.path is None:
            yield self._memory
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with locked(self.path.with_name(self.path.name + ".lock"), required=True):
                servers = self.all()
                yield servers
                self._write(self.path, servers)
        except OSError as error:
            raise ConfigError(f"cannot write {self.path}: {error.strerror}") from None
        except AuthError as error:  # the lock is taken: this is not about a login
            raise ConfigError(str(error)) from None

    @staticmethod
    def _write(path: Path, servers: Mapping[str, KnownServer]) -> None:
        entries: dict[str, Any] = {
            name: {"sha256": known.sha256, "accepted": known.accepted}
            for name, known in sorted(servers.items())
        }
        fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".known-servers-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"servers": entries}, handle, indent=2)
            os.replace(temp, path)
        except BaseException:
            Path(temp).unlink(missing_ok=True)
            raise


__all__ = ["KnownServer", "KnownServers", "PinnedServers", "parse_origin"]
