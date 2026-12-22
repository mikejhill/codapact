"""Names for servers and their certificates: origins (``host:port``) and fingerprints.

A fingerprint is the SHA-256 digest of the certificate's bytes. It is kept as 64
lower-case hex digits and shown as ``AA:BB:…``, the way ``openssl x509 -fingerprint
-sha256`` and browsers show it. It identifies a certificate and is not secret.
"""

from __future__ import annotations

import hashlib
import re

from codapact.core.errors import ConfigError, TransportError

_FINGERPRINT = re.compile(r"[0-9a-f]{64}")
_PREFIX = re.compile(r"(?i)sha-?256(?: fingerprint)?[:=]")


def fingerprint(certificate: bytes) -> str:
    """Return the fingerprint of a DER-encoded certificate."""
    return hashlib.sha256(certificate).hexdigest()


def parse_fingerprint(text: str) -> str:
    """Read a SHA-256 fingerprint: hex digits in any case, with or without colons.

    The ``sha256 Fingerprint=`` that ``openssl`` prints before it is accepted too.
    """
    plain = _PREFIX.sub("", text.strip(), count=1).replace(":", "").strip().lower()
    if not _FINGERPRINT.fullmatch(plain):
        raise ConfigError(
            f"{text!r} is not a SHA-256 certificate fingerprint (64 hex digits, colons optional)"
        )
    return plain


def show_fingerprint(value: str) -> str:
    """Return ``value`` as people compare it: ``AA:BB:…``."""
    upper = value.upper()
    return ":".join(upper[i : i + 2] for i in range(0, len(upper), 2))


def origin(host: str, port: int) -> str:
    """Return ``host:port`` in lower case, with brackets around an IPv6 address."""
    lowered = host.lower()
    return f"[{lowered}]:{port}" if ":" in lowered else f"{lowered}:{port}"


class UntrustedCertificateError(TransportError):
    """The server's certificate failed validation and is not one accepted for this server.

    Nothing was sent. ``fingerprint`` is the SHA-256 digest (hex) of the certificate the
    server presented; ``accepted`` is the one accepted earlier for this server, when there
    is one: the certificate has then changed. ``public`` tells that the server has a public
    address, where a valid certificate is the norm; it is false when a proxy hides it.
    """

    def __init__(
        self,
        origin: str,
        fingerprint: str,
        *,
        reason: str = "",
        accepted: str | None = None,
        public: bool = False,
    ) -> None:
        """Describe the server (``host:port``) and the certificate it presented."""
        self.origin = origin
        self.fingerprint = fingerprint
        self.reason = reason
        self.accepted = accepted
        self.public = public
        if accepted is None:
            why = f" ({reason})" if reason else ""
            message = (
                f"the certificate of {origin} is not trusted{why}; "
                f"its SHA-256 fingerprint is {show_fingerprint(fingerprint)}"
            )
        else:
            message = (
                f"the certificate of {origin} has changed and is not trusted: accepted "
                f"{show_fingerprint(accepted)}, but the server now presents "
                f"{show_fingerprint(fingerprint)}; "
                "someone may be intercepting the connection"
            )
        super().__init__(message)


__all__ = [
    "UntrustedCertificateError",
    "fingerprint",
    "origin",
    "parse_fingerprint",
    "show_fingerprint",
]
