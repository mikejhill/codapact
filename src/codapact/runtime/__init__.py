"""Python runtime for generated libraries and CLIs.

Depends only on ``codapact.core`` and ``codapact.model`` so it can ship as a
separate distribution later without code changes.
"""

from codapact.runtime.abstractions import (
    Authenticator,
    AuthProvider,
    CallContext,
    Credential,
    HttpRequest,
    HttpResponse,
    Middleware,
    Transport,
)
from codapact.runtime.auth import (
    BearerToken,
    ChainAuth,
    EnvAuth,
    FunctionAuthenticator,
    StaticAuth,
    response_cookies,
)
from codapact.runtime.client import RuntimeClient, load_model
from codapact.runtime.credentials import AuthContext, CommandAuth, StoreAuth
from codapact.runtime.errors import (
    ApiError,
    AuthError,
    ClientError,
    GraphQLResponseError,
    PrivateAddressError,
    ResponseTooLargeError,
    TransportError,
    UntrustedCertificateError,
    ValidationError,
)
from codapact.runtime.middleware import Retry
from codapact.runtime.oauth import (
    AuthorizationCodePKCE,
    ClientCredentials,
    DeviceCode,
    OAuth2,
    PasswordGrant,
)
from codapact.runtime.protocols.base import Exchange
from codapact.runtime.protocols.custom import ProtocolHandler, send_authorized

__all__ = [
    "ApiError",
    "AuthContext",
    "Authenticator",
    "AuthorizationCodePKCE",
    "BearerToken",
    "ClientCredentials",
    "CommandAuth",
    "DeviceCode",
    "FunctionAuthenticator",
    "OAuth2",
    "PasswordGrant",
    "PrivateAddressError",
    "ProtocolHandler",
    "StoreAuth",
    "AuthError",
    "AuthProvider",
    "CallContext",
    "ChainAuth",
    "ClientError",
    "Credential",
    "EnvAuth",
    "Exchange",
    "GraphQLResponseError",
    "HttpRequest",
    "HttpResponse",
    "Middleware",
    "ResponseTooLargeError",
    "Retry",
    "RuntimeClient",
    "StaticAuth",
    "Transport",
    "TransportError",
    "UntrustedCertificateError",
    "ValidationError",
    "load_model",
    "response_cookies",
    "send_authorized",
]
