"""State shared by protocol adapters."""

from __future__ import annotations

import json
import warnings
from collections.abc import Callable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from typing import Any
from urllib.parse import urlsplit

from codapact.model.api import Api, AuthScheme, Operation
from codapact.runtime.abstractions import (
    Authenticator,
    AuthProvider,
    CallContext,
    HttpRequest,
    HttpResponse,
    Middleware,
    Transport,
)
from codapact.runtime.codec import Codec
from codapact.runtime.errors import (
    AuthError,
    ClientError,
    ResponseValidationError,
    ResponseValidationWarning,
)
from codapact.runtime.middleware import chain
from codapact.runtime.redact import MASK, operation_has_secret

RESPONSE_VALIDATION_MODES = ("strict", "warn", "off")
MISMATCHES: ContextVar[list[str] | None] = ContextVar("codapact_mismatches", default=None)
"""Collects a call's contract mismatches instead of ``warnings``, whose recording is not
safe across threads: set it to a list around a call that runs beside others."""


@dataclass(frozen=True, slots=True)
class Exchange:
    """Everything an adapter needs to send one operation."""

    api: Api
    codec: Codec
    base_url: str
    transport: Transport
    auth: AuthProvider | None
    middleware: Sequence[Middleware]
    validate: bool
    user_agent: str
    response_validation: str = "strict"

    def send(
        self,
        operation: Operation,
        request: HttpRequest,
        authenticators: Sequence[tuple[AuthScheme, Authenticator]] = (),
        trace_url: Callable[[str], str] | None = None,
    ) -> HttpResponse:
        """Run the request through middleware, then authenticators, then the transport.

        Authenticators run innermost, so every retry is decorated afresh. On a 401, or
        a response an authenticator's ``expired(response, scheme)`` flags, each
        authenticator with a ``refresh(scheme)`` method is asked to refresh; if any
        succeeds the request is sent once more. A response still flagged as expired
        raises ``AuthError``.
        """
        headers = {"User-Agent": self.user_agent, **request.headers}
        request = HttpRequest(request.method, request.url, headers, request.body)
        terminal = self.transport.send
        if authenticators:
            terminal = _authenticated(self.transport, tuple(authenticators))
        if trace_url is None:  # the adapter cannot mask its own URL (a custom protocol)
            trace_url = partial(self._guarded_url, operation)
        context = CallContext(operation, trace_url=trace_url)
        return chain(self.middleware, context, terminal)(request)

    def _guarded_url(self, operation: Operation, url: str) -> str:
        """Show only the base URL's origin when ``operation`` may carry secrets."""
        return self.origin_url() if operation_has_secret(self.api, operation) else url

    def origin_url(self) -> str:
        """The base URL's scheme, host and port (no userinfo), then ``/***``."""
        base = urlsplit(self.base_url)
        port = f":{base.port}" if base.port else ""
        return f"{base.scheme}://{base.hostname or ''}{port}/{MASK}"

    def decode(self, value: Any, expr: Any, path: str) -> Any:
        """Decode a response value according to ``response_validation``.

        ``strict`` raises ``ResponseValidationError`` (carrying the leniently decoded
        data); ``warn`` emits one ``ResponseValidationWarning`` per mismatch (or adds it
        to ``MISMATCHES``) and returns the data; ``off`` returns the wire value untouched.
        """
        if expr is None or not self.validate or self.response_validation == "off":
            return value
        decoded, issues = self.codec.decode_lenient(value, expr, path)
        if not issues:
            return decoded
        if self.response_validation == "warn":
            collected = MISMATCHES.get()
            if collected is not None:
                collected.extend(str(issue) for issue in issues)
                return decoded
            for issue in issues:
                warnings.warn(str(issue), ResponseValidationWarning, stacklevel=2)
            return decoded
        raise ResponseValidationError(issues, decoded)


def _authenticated(
    transport: Transport, authenticators: tuple[tuple[AuthScheme, Authenticator], ...]
) -> Callable[[HttpRequest], HttpResponse]:
    def decorate(request: HttpRequest) -> HttpRequest:
        for scheme, authenticator in authenticators:
            request = authenticator.authenticate(request, scheme)
        return request

    def expired(response: HttpResponse) -> list[str]:
        """Names of the schemes whose authenticator says the session was rejected."""
        flagged = []
        for scheme, authenticator in authenticators:
            check = getattr(authenticator, "expired", None)
            if callable(check) and check(response, scheme):
                flagged.append(scheme.name)
        return flagged

    def send(request: HttpRequest) -> HttpResponse:
        response = transport.send(decorate(request))
        flagged = expired(response)
        if response.status != 401 and not flagged:
            return response
        refreshed = False
        for scheme, authenticator in authenticators:
            refresh = getattr(authenticator, "refresh", None)
            if callable(refresh) and refresh(scheme):
                refreshed = True
        if refreshed:
            response = transport.send(decorate(request))
            flagged = expired(response)
        if flagged:
            raise AuthError(
                f"the {', '.join(flagged)} session has expired or was rejected; sign in again"
            )
        return response

    return send


def parse_json(response: HttpResponse, operation: str) -> Any:
    """Decode a JSON body or raise ``ClientError``."""
    if not response.body:
        return None
    try:
        return json.loads(response.body)
    except (ValueError, UnicodeDecodeError):
        raise ClientError(f"{operation}: response is not valid JSON") from None
