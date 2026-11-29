"""L0 acquisition: read contract bytes safely, then parse JSON/YAML data-only."""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from codapact.core.errors import ContractError
from codapact.core.net import HttpRequest, SafeHttpClient
from codapact.core.structured import (  # noqa: F401 (re-exported for callers and tests)
    MAX_DEPTH,
    MAX_NODES,
    _UniqueKeyLoader,
    parse_data,
)

MAX_DOCUMENT_BYTES = 64_000_000
"""Default size cap for one contract document; ``source.max_bytes`` overrides it."""


@dataclass(frozen=True, slots=True)
class SourceDocument:
    """Raw contract bytes and where they came from."""

    uri: str
    content: bytes

    @property
    def text(self) -> str:
        """Decode as UTF-8."""
        try:
            return self.content.decode("utf-8")
        except UnicodeDecodeError:
            raise ContractError(f"{self.uri}: not valid UTF-8") from None


class Fetcher:
    """Read local files, or HTTP(S) URLs through the bounded client."""

    def __init__(self, http: SafeHttpClient | None = None) -> None:
        """Bind the HTTP client used for remote contracts."""
        self._http = http or SafeHttpClient(max_bytes=MAX_DOCUMENT_BYTES)

    def fetch(
        self, location: str, *, base: Path | None = None, max_bytes: int | None = None
    ) -> SourceDocument:
        """Return the bytes at ``location``; relative paths resolve against ``base``.

        ``max_bytes`` overrides the size cap (default ``MAX_DOCUMENT_BYTES``).
        """
        limit = MAX_DOCUMENT_BYTES if max_bytes is None else max_bytes
        if limit <= 0:
            raise ContractError("max_bytes must be positive")
        if location.startswith(("http://", "https://")):
            http = self._http
            if max_bytes is not None and http.max_bytes != limit:
                http = dataclasses.replace(http, max_bytes=limit)
            response = http.send(HttpRequest("GET", location, {"Accept": "*/*"}))
            if response.status != 200:
                raise ContractError(f"{location}: download returned HTTP {response.status}")
            return SourceDocument(location, response.body)
        path = Path(location)
        if base is not None and not path.is_absolute():
            path = base / path
        try:
            with path.open("rb") as handle:
                content = handle.read(limit + 1)
        except OSError:
            raise ContractError(f"{location}: cannot read file") from None
        if len(content) > limit:
            raise ContractError(
                f"{location}: exceeds {limit} bytes (raise it with source.max_bytes)"
            )
        return SourceDocument(str(path), content)


def parse_structured(document: SourceDocument) -> dict[str, Any]:
    """Parse JSON or data-only YAML. Rejects aliases, custom tags, and duplicate keys."""
    return parse_data(document.content, document.uri)
