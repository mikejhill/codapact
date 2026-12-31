"""Servers a person accepted: certificates by fingerprint, and private addresses.

A CLI keeps the certificates a person accepted in
``$XDG_CONFIG_HOME/<program>/known_servers.json``, one per server (``host:port``)::

    {"servers": {"nas.lan:8443": {"sha256": "5d41…", "accepted": "2026-12-22"}}}

They apply to that program only and never reach the operating system's trust store. A
fingerprint is not secret.

``private_servers.json`` beside it lists the servers allowed to have a private address::

    {"servers": {"https://nas.lan:8443": {"accepted": "2026-12-31"}}}

The two are separate permissions, and neither implies the other. A library reads neither
file: its caller passes ``server_fingerprints`` and ``allow_private``.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Callable, Generator, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, override

from codapact.core.certificates import UntrustedCertificateError, origin, parse_fingerprint
from codapact.core.errors import ConfigError, PrivateAddressError
from codapact.core.net import server_url, validate_url
from codapact.runtime.errors import AuthError
from codapact.runtime.locking import locked

RefusedServer = UntrustedCertificateError | PrivateAddressError
"""Why a server a person could accept was not contacted."""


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


def parse_server(text: str) -> str:
    """Read a server's URL as ``scheme://host:port``; without a scheme it is HTTPS.

    A path is dropped, so a base URL can be given as it is.
    """
    stripped = text.strip()
    try:
        return server_url(validate_url(stripped if "://" in stripped else "https://" + stripped))
    except ConfigError as error:
        raise ConfigError(f"{text!r} is not a server's URL: {error}") from None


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


def _today() -> str:
    return datetime.now(UTC).date().isoformat()


def _without_repeats[T](pairs: Iterable[tuple[str, T]]) -> dict[str, T]:
    """Build a dict, refusing a repeated key: which of its values counts is unclear."""
    found: dict[str, T] = {}
    for key, value in pairs:
        if key in found:
            raise ValueError(f"{key!r} appears twice")
        found[key] = value
    return found


@dataclass(slots=True)
class _SavedServers[Entry, Problem](ABC):
    """What a person accepted for each server of one program, kept in a small JSON file."""

    path: Path | None
    """``None`` keeps it in memory only."""
    ask: Callable[[Problem], bool] | None = None
    """Ask a person whether to accept a server; ``None`` when nobody can answer."""
    _memory: dict[str, Entry] = field(default_factory=dict)
    _declined: set[tuple[str, ...]] = field(default_factory=set)

    @staticmethod
    @abstractmethod
    def _read(name: str, entry: Any) -> tuple[str, Entry]:
        """Read one server of the file, whose name a person may have written another way."""

    @staticmethod
    @abstractmethod
    def _shown(entry: Entry) -> dict[str, str]:
        """Return what the file holds for one server."""

    def all(self) -> dict[str, Entry]:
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
                self._read(name, entry) for name, entry in data["servers"].items()
            )
        except FileNotFoundError:
            return {}
        except OSError as error:
            raise ConfigError(f"cannot read {self.path}: {error.strerror}") from None
        except (AttributeError, ConfigError, KeyError, TypeError, ValueError):
            raise ConfigError(
                f"{self.path} is damaged; correct it, or delete it to accept each server again"
            ) from None

    def _agreed(self, problem: Problem, *key: str) -> bool:
        """Ask about ``problem``, once per run for each ``key``."""
        if self.ask is None or key in self._declined:
            return False
        if self.ask(problem):
            return True
        self._declined.add(key)
        return False

    @contextlib.contextmanager
    def _changing(self) -> Generator[dict[str, Entry]]:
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

    def _write(self, path: Path, servers: Mapping[str, Entry]) -> None:
        entries = {name: self._shown(entry) for name, entry in sorted(servers.items())}
        fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"servers": entries}, handle, indent=2)
            os.replace(temp, path)
        except BaseException:
            Path(temp).unlink(missing_ok=True)
            raise


@dataclass(slots=True)
class KnownServers(_SavedServers[KnownServer, UntrustedCertificateError]):
    """The certificates accepted for one program, by ``host:port``."""

    @staticmethod
    @override
    def _read(name: str, entry: Any) -> tuple[str, KnownServer]:
        known = KnownServer(parse_fingerprint(entry["sha256"]), str(entry.get("accepted", "")))
        return parse_origin(name), known

    @staticmethod
    @override
    def _shown(entry: KnownServer) -> dict[str, str]:
        return {"sha256": entry.sha256, "accepted": entry.accepted}

    def accepted(self, origin: str) -> str | None:
        """Return the fingerprint accepted for ``origin``."""
        known = self.all().get(origin)
        return known.sha256 if known else None

    def offer(self, problem: UntrustedCertificateError) -> bool:
        """Ask once per run about an unknown or changed certificate, and save it when accepted.

        A yes replaces only the certificate the question named. Another command may have
        accepted or removed one for this server meanwhile. That decision stays: the caller
        checks again and finds that the two differ.
        """
        if not self._agreed(problem, problem.origin, problem.fingerprint):
            return False
        with self._changing() as servers:
            now = servers.get(problem.origin)
            if (now.sha256 if now else None) == problem.accepted:
                servers[problem.origin] = KnownServer(problem.fingerprint, _today())
        return True

    def offer_replacement(self, problem: UntrustedCertificateError) -> bool:
        """Ask once per run about a changed certificate, as ``offer`` does."""
        return self.offer(problem)

    def add(self, origin: str, sha256: str) -> str | None:
        """Trust ``sha256`` for ``origin``; return the fingerprint it replaces, if any."""
        with self._changing() as servers:
            before = servers.get(origin)
            servers[origin] = KnownServer(sha256, _today())
        return before.sha256 if before else None

    def remove(self, origin: str) -> str | None:
        """Forget ``origin``; return the fingerprint that was accepted, if any."""
        with self._changing() as servers:
            before = servers.pop(origin, None)
        return before.sha256 if before else None


@dataclass(slots=True)
class PrivateServers(_SavedServers[str, PrivateAddressError]):
    """The servers one program may reach at a private address, with the date of each approval.

    The approval names the server (``scheme://host:port``), not the address it had: home
    networks hand out new addresses, and whoever controls the name could send it to a
    public address without any question. HTTPS still proves which server answers.
    """

    @staticmethod
    @override
    def _read(name: str, entry: Any) -> tuple[str, str]:
        return parse_server(name), str(entry.get("accepted", ""))

    @staticmethod
    @override
    def _shown(entry: str) -> dict[str, str]:
        return {"accepted": entry}

    def allows(self, server: str) -> bool:
        """Whether a person allowed ``server``."""
        return server in self.all()

    def offer(self, problem: PrivateAddressError) -> bool:
        """Ask once per run about a private server, and save it when allowed."""
        if not self._agreed(problem, problem.server):
            return False
        self.add(problem.server)
        return True

    def add(self, server: str) -> None:
        """Allow ``server``; an earlier approval keeps its date."""
        with self._changing() as servers:
            servers.setdefault(server, _today())

    def remove(self, server: str) -> bool:
        """Forget ``server``; return whether it was allowed."""
        with self._changing() as servers:
            return servers.pop(server, None) is not None


__all__ = [
    "KnownServer",
    "KnownServers",
    "PinnedServers",
    "PrivateServers",
    "RefusedServer",
    "parse_origin",
    "parse_server",
]
