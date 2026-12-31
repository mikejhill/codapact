"""Bounded HTTP primitives shared by contract acquisition and the runtime.

Guarantees: DNS is resolved once and only the checked addresses are connected
to, in resolver order until one accepts; private and reserved destinations and
plaintext HTTP require explicit opt-in, for every server (``allow_private``) or for
one (``PrivateAccess``); redirects are never followed (3xx
responses are returned as they are); response bodies are size-bounded; TLS
verifies the original hostname.

Trust: certificates are verified against the operating system's trust store
(Windows certificate store, macOS keychain, the system bundle elsewhere) through
``truststore``, so TLS-inspecting corporate proxies whose root is installed there
work. ``SSL_CERT_FILE`` names a PEM bundle to use instead. When that fails, a
``ServerTrust`` may vouch for one exact certificate of one server by its fingerprint.
The certificate is then read on a connection without validation, and nothing is sent on
it unless the fingerprint matches. ``insecure`` turns validation off altogether.

Proxies: ``HTTPS_PROXY``/``HTTP_PROXY``/``NO_PROXY`` (any case) are honoured
unless ``trust_env`` is false or ``proxy`` is set explicitly. HTTPS goes through
a ``CONNECT`` tunnel, so TLS is still end-to-end with the origin. Through a
proxy the proxy resolves DNS; destinations that are IP literals or
``localhost`` are still checked against the private-network policy.
"""

from __future__ import annotations

import functools
import http.client
import ipaddress
import os
import socket
import ssl
import time
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable
from urllib.parse import SplitResult, urlsplit

from codapact.core.certificates import UntrustedCertificateError, fingerprint, origin
from codapact.core.errors import (
    ConfigError,
    PlaintextError,
    PrivateAddressError,
    ResponseTooLargeError,
    TransportError,
)

DEFAULT_MAX_BYTES = 10_000_000


@dataclass(frozen=True, slots=True)
class HttpRequest:
    """One outbound HTTP request."""

    method: str
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes | None = None


@dataclass(frozen=True, slots=True)
class HttpResponse:
    """One buffered HTTP response."""

    status: int
    headers: dict[str, str]
    body: bytes

    def header(self, name: str) -> str | None:
        """Return a header value using case-insensitive lookup."""
        lowered = name.lower()
        return next((v for k, v in self.headers.items() if k.lower() == lowered), None)


def merge_headers(pairs: Iterable[tuple[str, str]]) -> dict[str, str]:
    """Fold repeated response headers into one value per name (first spelling wins).

    Repeated headers are joined with ``", "`` as RFC 9110 allows, except ``Set-Cookie``,
    whose values may contain commas: they are joined with newlines, one cookie per line.
    """
    merged: dict[str, str] = {}
    names: dict[str, str] = {}
    for name, value in pairs:
        key = name.lower()
        if key not in names:
            names[key] = name
            merged[name] = value
            continue
        separator = "\n" if key == "set-cookie" else ", "
        merged[names[key]] += separator + value
    return merged


def validate_url(url: str) -> SplitResult:
    """Reject URLs that are ambiguous or carry credentials or fragments."""
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url):
        raise ConfigError("URL contains whitespace or control characters")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise ConfigError("URL is malformed") from None
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.fragment
        or port == 0
    ):
        raise ConfigError("URL must be HTTP(S) with a host and no credentials or fragment")
    return parts


class ServerTrust(Protocol):
    """Which certificates to trust although normal validation rejects them."""

    def accepted(self, origin: str) -> str | None:
        """Return the fingerprint accepted for ``origin`` (``host:port``), if any."""

    def offer(self, problem: UntrustedCertificateError) -> bool:
        """Ask whether to accept an unknown certificate, and record it if so.

        Called while no connection is open, and never for a certificate that differs from
        the accepted one.
        """


@runtime_checkable
class ReplacingTrust(ServerTrust, Protocol):
    """A ``ServerTrust`` that can also ask about a changed certificate.

    A separate method, so one that records whatever it is offered never replaces a
    certificate silently.
    """

    def offer_replacement(self, problem: UntrustedCertificateError) -> bool:
        """Ask whether the new certificate may replace ``problem.accepted``, and record it."""


def server_url(parts: SplitResult) -> str:
    """Return ``scheme://host:port`` of a validated URL, the port always included."""
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return f"{parts.scheme}://{origin(parts.hostname or '', port)}"


def is_public_literal(url: str) -> bool:
    """Whether the host of ``url`` is itself a public IP address."""
    addresses = _literal_addresses(validate_url(url).hostname or "")
    return any(_is_global(a) for a in addresses)


class PrivateAccess(Protocol):
    """Which servers may be reached although their address is private."""

    def allows(self, server: str) -> bool:
        """Whether ``server`` (``scheme://host:port``) may have a private address."""

    def offer(self, problem: PrivateAddressError) -> bool:
        """Ask whether to allow a server, and record it if so. No connection is open."""


@dataclass(frozen=True, slots=True)
class SafeHttpClient:
    """Single-request HTTP client enforcing the module guarantees."""

    allow_private: bool = False
    timeout: float = 30.0
    max_bytes: int = DEFAULT_MAX_BYTES
    proxy: str | None = None
    trust_env: bool = True
    insecure: bool = False
    """Skip certificate validation: anyone on the network path can pose as the server."""
    trust: ServerTrust | None = None
    """Certificates to accept when normal validation fails."""
    private: PrivateAccess | None = None
    """Servers allowed to have a private address while ``allow_private`` is off."""

    def __post_init__(self) -> None:
        """Validate limits."""
        if not 0 < self.timeout <= 600:
            raise ConfigError("timeout must be in (0, 600] seconds")
        if self.max_bytes <= 0:
            raise ConfigError("max_bytes must be positive")
        if not isinstance(self.insecure, bool):  # "false" from the environment is truthy
            raise ConfigError("insecure must be True or False")
        if self.proxy is not None:
            _validate_proxy(self.proxy)

    def proxy_for(self, url: str) -> str | None:
        """Return the proxy URL to use for ``url``, or ``None`` for a direct connection."""
        if self.proxy is not None:
            return self.proxy
        if not self.trust_env:
            return None
        parts = urlsplit(url)
        proxies = urllib.request.getproxies_environment()
        chosen = proxies.get(parts.scheme)
        if not chosen:
            return None
        if bypass_proxy(parts.hostname or "", proxies.get("no", "")):
            return None
        if "://" not in chosen:
            chosen = "http://" + chosen
        _validate_proxy(chosen)
        return chosen

    def send(self, request: HttpRequest) -> HttpResponse:
        """Send a request and return the bounded, buffered response."""
        parts = validate_url(request.url)
        proxy = self.proxy_for(request.url)
        target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        if proxy is not None and parts.scheme == "http":
            # Plain HTTP through a proxy uses the absolute URI as the request target.
            target = request.url
        connection = self._connection(parts, proxy)
        try:
            connection.request(request.method, target, request.body, request.headers)
            response = connection.getresponse()
            body = response.read(self.max_bytes + 1)
        except ValueError:  # never quoted: it can be a credential
            raise TransportError("a request header has characters HTTP cannot carry") from None
        except (OSError, http.client.HTTPException) as error:
            raise TransportError(f"HTTP request failed: {type(error).__name__}") from None
        finally:
            connection.close()
        if len(body) > self.max_bytes:
            raise ResponseTooLargeError(self.max_bytes)
        return HttpResponse(response.status, merge_headers(response.getheaders()), body)

    def reach(self, url: str) -> None:
        """Connect to the server of ``url`` as ``send`` does, and send it no request.

        Raises what ``send`` would, and offers to accept the server as ``send`` does. Plain
        HTTP through a proxy reaches only the proxy.
        """
        self._connection(validate_url(url), self.proxy_for(url)).close()

    def _connection(self, parts: SplitResult, proxy: str | None) -> http.client.HTTPConnection:
        """Open a connection to a server that may be reached and whose certificate passes."""
        host = parts.hostname or ""
        port = parts.port or (443 if parts.scheme == "https" else 80)
        if parts.scheme == "http" and not self.allow_private and self.private is None:
            raise PlaintextError(_PLAINTEXT_MESSAGE)
        if proxy is not None:
            self._permit(parts, _literal_addresses(host))
            proxy_parts = urlsplit(proxy)
            connect_host = proxy_parts.hostname or ""
            connect_port = proxy_parts.port or (443 if proxy_parts.scheme == "https" else 80)
            addresses = self._resolve(connect_host, connect_port)
        else:
            connect_host, connect_port = host, port
            addresses = self._resolve(host, port)
            self._permit(parts, addresses)

        def dial() -> socket.socket:
            sock = _connect(addresses, connect_port, self.timeout)
            if proxy is not None and parts.scheme == "https":
                try:
                    _tunnel(sock, host, port, self.timeout)
                except BaseException:
                    sock.close()
                    raise
            return sock

        connection = http.client.HTTPConnection(host, port, timeout=self.timeout)
        try:
            if parts.scheme == "https":
                public = proxy is None and all(_is_global(a) for a in addresses)
                connection.sock = self._secure(dial, host, port, public=public)
            else:
                connection.sock = dial()
        except (OSError, UnicodeError) as error:  # UnicodeError: a host name a proxy cannot take
            raise TransportError(f"HTTP request failed: {type(error).__name__}") from None
        return connection

    def permission_applies(self, url: str) -> bool:
        """Whether allowing just this server could let ``url`` through, without a lookup.

        It never does for a public address, nor for plain HTTP to a name a proxy resolves.
        """
        parts = validate_url(url)
        if is_public_literal(url):
            return False
        known = bool(_literal_addresses(parts.hostname or ""))
        return known or parts.scheme == "https" or self.proxy_for(url) is None

    def _permit(self, parts: SplitResult, addresses: list[str]) -> None:
        """Refuse a private or plaintext destination that nobody allowed.

        ``addresses`` is empty when a proxy resolves the name. Allowing one server covers
        plain HTTP only while all its addresses are known to be private: over HTTP nothing
        else would notice that the name now leads to a server on the internet.
        """
        if self.allow_private:
            return
        private = tuple(a for a in addresses if not _is_global(a))
        plaintext = parts.scheme == "http"
        if plaintext and (not private or len(private) < len(addresses)):
            raise PlaintextError(_PLAINTEXT_MESSAGE)
        if not private:
            return
        server = server_url(parts)
        if self.private is not None and self.private.allows(server):
            return
        problem = PrivateAddressError(
            _PLAINTEXT_MESSAGE if plaintext else _PRIVATE_MESSAGE,
            server,
            tuple(dict.fromkeys(private)),
            plaintext=plaintext,
        )
        if self.private is None or not self.private.offer(problem):
            raise problem

    def _secure(
        self, dial: Callable[[], socket.socket], host: str, port: int, *, public: bool
    ) -> ssl.SSLSocket:
        """Return a TLS connection to a server that is validated, accepted, or unchecked.

        ``dial`` opens a new connection to the server. The returned connection is always
        the one whose certificate was checked, so no other can take its place.
        """
        if self.insecure:
            return _handshake(dial(), _unverified_context(), host)
        try:
            context = tls_context(os.environ.get("SSL_CERT_FILE") or None)
            return _handshake(dial(), context, host)
        except ssl.SSLCertVerificationError as error:
            # Set by OpenSSL and by truststore, whose codes and texts differ.
            reason = str(getattr(error, "verify_message", "") or "")
        name = origin(host, port)
        offered = False
        while True:
            sock = _handshake(dial(), _unverified_context(), host)
            try:
                presented = fingerprint(sock.getpeercert(binary_form=True) or b"")
                accepted = self.trust.accepted(name) if self.trust is not None else None
            except BaseException:
                sock.close()
                raise
            if presented == accepted:
                return sock
            sock.close()
            problem = UntrustedCertificateError(
                name, presented, reason=reason, accepted=accepted, public=public
            )
            if offered or not self._offer(problem):
                raise problem
            offered = True  # an answer can take minutes: dial and check again

    def _offer(self, problem: UntrustedCertificateError) -> bool:
        if problem.accepted is None:
            return self.trust is not None and self.trust.offer(problem)
        return isinstance(self.trust, ReplacingTrust) and self.trust.offer_replacement(problem)

    @staticmethod
    def _resolve(host: str, port: int) -> list[str]:
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError:
            raise TransportError(f"cannot resolve host {host!r}") from None
        addresses = [str(info[4][0]) for info in infos]
        if not addresses:
            raise TransportError(f"cannot resolve host {host!r}")
        return addresses


def _literal_addresses(host: str) -> list[str]:
    """Return the address ``host`` is known to have without a lookup, which a proxy does."""
    if host.lower() == "localhost" or host.lower().endswith(".localhost"):
        return ["127.0.0.1"]
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return []
    return [host]


@functools.cache
def tls_context(cafile: str | None = None) -> ssl.SSLContext:
    """Return the client TLS context: ``cafile`` if given, else the OS trust store."""
    if cafile:
        try:
            context = ssl.create_default_context(cafile=cafile)
        except OSError:
            raise ConfigError(f"SSL_CERT_FILE {cafile!r} is not a readable PEM bundle") from None
    else:
        try:
            import truststore  # noqa: PLC0415 - optional at import time

            context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        except ImportError:  # pragma: no cover - truststore is a dependency
            context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def _unverified_context() -> ssl.SSLContext:
    """Return a TLS context that accepts any certificate; the caller decides on trust."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def _handshake(sock: socket.socket, context: ssl.SSLContext, host: str) -> ssl.SSLSocket:
    """Start TLS on ``sock``, which is closed when that fails."""
    try:
        return context.wrap_socket(sock, server_hostname=host)
    except BaseException:
        sock.close()
        raise


_PLAINTEXT_MESSAGE = (
    "plaintext HTTP requires allow_private "
    "(generated CLIs: --allow-private or <PREFIX>_ALLOW_PRIVATE=1)"
)
_PRIVATE_MESSAGE = (
    "private or reserved destination requires allow_private "
    "(generated CLIs: --allow-private or <PREFIX>_ALLOW_PRIVATE=1)"
)
MAX_TUNNEL_RESPONSE = 65_536


def bypass_proxy(host: str, no_proxy: str) -> bool:
    """Return whether ``host`` matches a ``NO_PROXY`` list.

    Entries are comma-separated: ``*`` matches everything, ``example.com`` and
    ``.example.com`` match the domain and its subdomains, IP literals match
    exactly, and CIDR blocks (``10.0.0.0/8``) match addresses inside them.
    """
    host = host.lower().strip("[]")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    for raw in no_proxy.split(","):
        entry = raw.strip().lower()
        if not entry:
            continue
        if entry == "*":
            return True
        if address is not None and "/" in entry:
            try:
                if address in ipaddress.ip_network(entry, strict=False):
                    return True
            except ValueError:
                continue
            continue
        entry = entry.strip("[]")
        if ":" in entry and entry.count(":") == 1:
            entry = entry.split(":", 1)[0]  # host:port
        domain = entry.lstrip(".").removeprefix("*.")
        if host == domain or host.endswith("." + domain):
            return True
    return False


def _validate_proxy(url: str) -> None:
    """Accept only ``http://`` proxies; TLS to the proxy itself is not supported."""
    if validate_url(url).scheme != "http":
        raise ConfigError("proxy URL must use http:// (TLS to the proxy is not supported)")


def _is_global(address: str) -> bool:
    return ipaddress.ip_address(address.split("%")[0]).is_global


def _connect(addresses: list[str], port: int, timeout: float) -> socket.socket:
    """Connect to the first address that accepts; all attempts share one ``timeout``.

    ``localhost`` can resolve to ``::1`` before ``127.0.0.1`` while the server listens on
    only one of them. Nothing has been sent yet, so trying the next address is always safe.
    """
    deadline = time.monotonic() + timeout
    remaining = timeout
    failure: OSError | None = None
    for address in addresses:
        if remaining <= 0:
            break
        try:
            sock = socket.create_connection((address, port), timeout=remaining)
        except OSError as error:
            failure = error
            remaining = deadline - time.monotonic()
        else:
            sock.settimeout(timeout)  # the shared budget is for connecting only
            return sock
    raise failure or OSError("no address to connect to")


def _tunnel(sock: socket.socket, host: str, port: int, timeout: float) -> None:
    """Open a ``CONNECT`` tunnel through an HTTP proxy on an already-connected socket."""
    authority = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    sock.settimeout(timeout)
    sock.sendall(f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n\r\n".encode("ascii"))
    received = b""
    while b"\r\n\r\n" not in received:
        chunk = sock.recv(4096)
        if not chunk:
            raise TransportError("proxy closed the connection during CONNECT")
        received += chunk
        if len(received) > MAX_TUNNEL_RESPONSE:
            raise TransportError("proxy CONNECT response is too large")
    status_line = received.split(b"\r\n", 1)[0].decode("latin-1")
    fields = status_line.split(" ", 2)
    if len(fields) < 2 or not fields[0].startswith("HTTP/") or fields[1] != "200":
        raise TransportError(f"proxy refused CONNECT: {status_line.strip()}")
