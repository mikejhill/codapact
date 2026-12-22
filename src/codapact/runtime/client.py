"""The engine behind every generated Python client.

Generated code is a typed facade: each method gathers its arguments into the
model's parameter shape and calls ``RuntimeClient.call`` with an operation
name. Validation, protocol selection, auth, retries, and decoding live here,
once, behind replaceable seams.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from importlib.resources.abc import Traversable
from typing import Any
from urllib.parse import parse_qs, urlsplit

from codapact import __version__
from codapact.core.errors import ConfigError
from codapact.core.net import SafeHttpClient, validate_url
from codapact.model.api import Api, CursorPagination, HttpBinding, Operation, PagePagination
from codapact.model.rewrite import sends_null, unwrap
from codapact.model.serialize import loads
from codapact.model.types import Primitive, ScalarKind
from codapact.runtime.abstractions import AuthProvider, Middleware, ProtocolAdapter, Transport
from codapact.runtime.codec import Codec
from codapact.runtime.errors import ClientError, ValidationError
from codapact.runtime.extensions import resolve_hook, run_after, run_before
from codapact.runtime.middleware import Retry
from codapact.runtime.protocols.base import RESPONSE_VALIDATION_MODES, Exchange
from codapact.runtime.protocols.custom import CustomAdapter, ProtocolSpec
from codapact.runtime.protocols.graphql import GraphQLAdapter
from codapact.runtime.protocols.http import HttpAdapter
from codapact.runtime.trust import PinnedServers

AdapterFactory = Callable[[Exchange], ProtocolAdapter]
DEFAULT_ADAPTERS: tuple[AdapterFactory, ...] = (HttpAdapter, GraphQLAdapter)
MAX_PAGES = 10_000
DEFAULT_MAX_RESPONSE_BYTES = 100_000_000
"""Largest response body the default transport accepts (100 MB)."""


def load_model(resource: Traversable) -> Api:
    """Load a bundled model document."""
    return loads(resource.read_bytes())


class RuntimeClient:
    """Execute model operations. All collaborators are injectable."""

    def __init__(
        self,
        api: Api,
        *,
        base_url: str | None = None,
        auth: AuthProvider | None = None,
        transport: Transport | None = None,
        middleware: Sequence[Middleware] | None = None,
        adapters: Sequence[AdapterFactory] = DEFAULT_ADAPTERS,
        validate: bool = True,
        timeout: float = 30.0,
        allow_private: bool = False,
        user_agent: str | None = None,
        response_validation: str = "strict",
        proxy: str | None = None,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        protocols: Mapping[str, ProtocolSpec] | None = None,
        hooks: Sequence[Any] = (),
        insecure: bool = False,
        server_fingerprints: Mapping[str, str] | None = None,
    ) -> None:
        """Configure the client; ``base_url`` defaults to the model's first server.

        ``response_validation`` is ``strict`` (mismatching responses raise
        ``ResponseValidationError``), ``warn`` (emit ``ResponseValidationWarning`` and
        return the data), or ``off``. ``proxy`` overrides the ``HTTPS_PROXY`` environment.
        ``max_response_bytes`` caps each response body of the default transport.
        ``protocols`` maps custom protocol names (``CustomBinding.protocol``) to handler
        factories or ``"module:attribute"`` import strings; see ``runtime.protocols.custom``.
        ``hooks`` are call hooks (``before``/``after``) or import strings naming them; see
        ``runtime.extensions``.
        ``server_fingerprints`` maps a server (``"nas.lan:8443"``; the port defaults to 443)
        to the SHA-256 fingerprint of the certificate to trust when normal validation fails,
        e.g. a self-signed one. ``insecure`` skips certificate validation, so anyone on the
        network path can pose as the server. Like ``allow_private`` and ``proxy``, both
        configure the default transport and have no effect on a ``transport`` you pass.
        """
        if response_validation not in RESPONSE_VALIDATION_MODES:
            raise ConfigError(
                f"response_validation must be one of {', '.join(RESPONSE_VALIDATION_MODES)}"
            )
        url = base_url or (api.servers[0].url if api.servers else None)
        if not url:
            raise ConfigError("base_url is required: the contract declares no server")
        validate_url(url)
        self.api = api
        self.base_url = url.rstrip("/")
        self._operations = {op.name: op for op in api.operations}
        self._codec = Codec(api)
        self._validate = validate
        self._hooks = tuple(resolve_hook(hook) for hook in hooks)
        exchange = Exchange(
            api=api,
            codec=self._codec,
            base_url=self.base_url,
            transport=transport
            or SafeHttpClient(
                allow_private=allow_private,
                timeout=timeout,
                proxy=proxy,
                max_bytes=max_response_bytes,
                insecure=insecure,
                trust=PinnedServers(server_fingerprints) if server_fingerprints else None,
            ),
            auth=auth,
            middleware=tuple(middleware) if middleware is not None else (Retry(),),
            validate=validate,
            user_agent=user_agent or f"codapact/{__version__}",
            response_validation=response_validation,
        )
        self._adapters = (
            CustomAdapter(exchange, protocols or {}),
            *(factory(exchange) for factory in adapters),
        )

    def call(self, operation_name: str, arguments: dict[str, Any]) -> Any:
        """Validate and encode arguments, execute, and return the decoded result."""
        operation = self._operation(operation_name)
        result = self._execute(operation, arguments)
        return run_after(self._hooks, operation, result) if self._hooks else result

    def _execute(self, operation: Operation, arguments: dict[str, Any]) -> Any:
        """Run ``before`` hooks, encode, and execute; the result is not yet hooked."""
        if self._hooks:
            arguments = run_before(self._hooks, operation, arguments)
        adapter = next((a for a in self._adapters if a.supports(operation)), None)
        if adapter is None:
            raise ClientError(f"no protocol adapter can execute {operation.name!r}")
        return adapter.call(operation, self._encode(operation, arguments, _protocol(adapter)))

    def paginate(
        self, operation_name: str, arguments: dict[str, Any], *, max_items: int | None = None
    ) -> Iterator[Any]:
        """Yield items across pages using the operation's declared pagination.

        Cursors and item lists come from the page as decoded; ``after`` hooks then run on
        each item, so a hook that reshapes results cannot break paging.
        """
        operation = self._operation(operation_name)
        strategy = operation.pagination
        if strategy is None:
            raise ClientError(f"{operation_name!r} is not paginated")
        arguments = dict(arguments)
        if isinstance(strategy, PagePagination) and arguments.get(strategy.page_param) is None:
            # Send the first page explicitly so ``start`` (or the param's default) is honoured.
            param = next((p for p in operation.params if p.name == strategy.page_param), None)
            default = param.default if param is not None else None
            arguments[strategy.page_param] = strategy.start if default is None else default
        produced = 0
        for _ in range(MAX_PAGES):
            page = self._execute(operation, arguments)
            items = _dig(page, strategy.items) or []
            for item in items:
                if max_items is not None and produced >= max_items:
                    return
                produced += 1
                yield run_after(self._hooks, operation, item) if self._hooks else item
            if max_items is not None and produced >= max_items:
                return  # the next page is not needed
            if isinstance(strategy, CursorPagination):
                cursor = _cursor(
                    self.api, _dig(page, strategy.next_cursor), operation, strategy.cursor_param
                )
                if _ended(cursor) or not items:
                    return
                arguments[strategy.cursor_param] = cursor
            elif isinstance(strategy, PagePagination):
                if not items:
                    return
                arguments[strategy.page_param] = int(arguments[strategy.page_param]) + 1
            else:
                if not items:
                    return
                arguments[strategy.offset_param] = int(
                    arguments.get(strategy.offset_param) or 0
                ) + len(items)
        raise ClientError(f"{operation_name!r} exceeded {MAX_PAGES} pages")

    def _operation(self, name: str) -> Operation:
        try:
            return self._operations[name]
        except KeyError:
            raise ClientError(f"unknown operation {name!r}") from None

    def _encode(
        self, operation: Operation, arguments: dict[str, Any], protocol: str | None = None
    ) -> dict[str, Any]:
        known = {p.name for p in operation.params}
        unknown = set(arguments) - known
        if unknown:
            raise ValidationError(operation.name, f"unknown arguments {sorted(unknown)}")
        encoded: dict[str, Any] = {}
        for param in operation.params:
            if param.name not in arguments and param.default is not None:
                arguments = {**arguments, param.name: param.default}
            if param.name not in arguments:
                if param.required:
                    raise ValidationError(f"{operation.name}.{param.name}", "is required")
                continue
            if arguments[param.name] is None and not sends_null(
                self.api, operation, param.name, param.type, protocol
            ):
                # None means "omit" unless null can be sent: the type admits it and the
                # binding carries it (a JSON body, GraphQL variables).
                if param.required:
                    raise ValidationError(
                        f"{operation.name}.{param.name}",
                        "is required and cannot be null here",
                    )
                continue
            value = arguments[param.name]
            encoded[param.name] = (
                self._codec.encode(value, param.type, f"{operation.name}.{param.name}")
                if self._validate
                else value
            )
        return encoded


def _protocol(adapter: ProtocolAdapter) -> str:
    """Name the protocol an adapter speaks, for ``sends_null``."""
    if isinstance(adapter, CustomAdapter):
        return "custom"
    if isinstance(adapter, HttpAdapter):
        return "http"
    if isinstance(adapter, GraphQLAdapter):
        return "graphql"
    return type(adapter).__name__


_LINK = re.compile(r"(?i)https?://|\.{0,2}/")
_INTEGER = re.compile(r"[+-]?[0-9]+")


def _cursor(api: Api, value: Any, operation: Operation, param: str) -> Any:
    """Return the next cursor; a next-page link (``/x?cursor=abc``) yields its cursor value.

    APIs such as Confluence v2 return the next page as a link rather than a bare cursor.
    A value is a link when it is an absolute ``http(s)`` URL, or a path (``/``, ``./``,
    ``../``) with a query; any other value is an opaque cursor, sent back unchanged. A link
    must carry the cursor parameter with one non-blank value (repeats of it are fine),
    otherwise paging ends, so it never loops on the same page.
    """
    if not isinstance(value, str) or not _LINK.match(value):
        return value
    if not value.lower().startswith(("http://", "https://")) and "?" not in value:
        return value
    placed = operation.binding(HttpBinding)
    params = placed.params if placed else ()
    wire = next((b.wire_name for b in params if b.param == param), param)
    try:
        query = urlsplit(value).query
    except ValueError:  # a malformed link: no next page we can request
        return None
    found = parse_qs(query, keep_blank_values=True).get(wire, [])
    if not found or any(not v.strip() for v in found) or len(set(found)) != 1:
        return None
    cursor = found[0]
    declared = next((p.type for p in operation.params if p.name == param), None)
    target = unwrap(api, declared) if declared is not None else None
    if isinstance(target, Primitive) and target.scalar is ScalarKind.INTEGER:
        try:
            return int(cursor) if _INTEGER.fullmatch(cursor) else None
        except ValueError:  # too many digits to convert
            return None
    return cursor


def _ended(cursor: Any) -> bool:
    """Whether a next cursor means "no more pages": missing, false, or empty (but not 0)."""
    if cursor is None or cursor is False:
        return True
    return not cursor and not isinstance(cursor, int | float)


def _dig(value: Any, path: tuple[str, ...]) -> Any:
    for part in path:
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


__all__ = ["RuntimeClient", "load_model"]
