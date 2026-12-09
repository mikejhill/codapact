"""Credential sources beyond plain environment variables, and the CLI's default chain.

Resolution order for a generated CLI (first hit wins):

1. ``<PREFIX>_AUTH_PLUGIN=package.module:factory``: bespoke code (``PluginAuth``).
2. ``<PREFIX>_<SCHEME>`` (``_USERNAME``/``_PASSWORD`` for basic): ``EnvAuth``.
3. ``<PREFIX>_<SCHEME>_COMMAND``: a command that prints the secret, such as
   ``gh auth token`` or ``op read op://vault/item/token`` (``CommandAuth``).
4. ``<PREFIX>_<SCHEME>_CLIENT_ID`` + ``_CLIENT_SECRET``: OAuth 2.0 client
   credentials, fetched and refreshed automatically (``OAuthClientAuth``).
5. What ``<program> auth login`` stored in the keyring or credentials file
   (``StoreAuth``), including OAuth tokens that refresh themselves. A basic login
   saved without its password (``auth login --no-save-secret``) keeps only the
   username; the password then comes from ``<PREFIX>_<SCHEME>_PASSWORD`` or, on a
   terminal, a hidden prompt the first time a request needs it (``AskedPassword``).
"""

from __future__ import annotations

import base64
import importlib
import os
import shlex
import subprocess
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from typing import Any, override

from codapact.core.errors import ConfigError
from codapact.core.naming import env_variable
from codapact.model.api import Api, AuthKind, AuthScheme
from codapact.runtime.abstractions import (
    AuthProvider,
    Credential,
    HttpRequest,
    Secret,
    Transport,
)
from codapact.runtime.auth import ChainAuth, EnvAuth, StaticAuth, auth_hint, with_headers
from codapact.runtime.browser import BrowserAuth
from codapact.runtime.errors import AuthError
from codapact.runtime.oauth import (
    ClientAuth,
    OAuth2,
    OAuthSettings,
    Token,
    TokenEndpoint,
    TokenStore,
    grant_for_scheme,
    store_location,
)

COMMAND_TIMEOUT = 60.0


@dataclass(slots=True)
class CommandAuth:
    """Run ``<PREFIX>_<SCHEME>_COMMAND`` and use its first output line as the secret.

    For basic auth the line is ``username:password``. The command runs without a
    shell, once per process, and its output is never logged.
    """

    prefix: str
    environ: Mapping[str, str]
    run: Callable[[list[str]], str] | None = None
    _cache: dict[str, Credential] = field(default_factory=dict)

    def variable(self, scheme: AuthScheme) -> str:
        """Return the variable naming the command."""
        return env_variable(self.prefix, scheme.name) + "_COMMAND"

    def hint(self, scheme: AuthScheme) -> str:
        """Tell a person how to use a command."""
        if scheme.kind is AuthKind.CUSTOM:
            return ""
        return f"set {self.variable(scheme)} to a command that prints it"

    def credential(self, scheme: AuthScheme) -> Credential | None:
        """Run the command (once) and return its output as a credential."""
        if scheme.kind is AuthKind.CUSTOM:
            return None
        command = self.environ.get(self.variable(scheme), "").strip()
        if not command:
            return None
        if scheme.name not in self._cache:
            output = (self.run or _run)(split_command(command))
            line = output.strip().splitlines()[0].strip() if output.strip() else ""
            if not line:
                raise AuthError(f"{self.variable(scheme)} printed nothing")
            if scheme.kind is AuthKind.BASIC:
                user, sep, password = line.partition(":")
                if not sep:
                    raise AuthError(f"{self.variable(scheme)} must print username:password")
                self._cache[scheme.name] = Credential(password, user)
            else:
                self._cache[scheme.name] = Credential(line)
        return self._cache[scheme.name]


def split_command(command: str, *, windows: bool = os.name == "nt") -> list[str]:
    """Split a command line into argv without a shell.

    POSIX rules apply except on Windows, where backslashes are path separators:
    there, quotes (single or double) group words and are removed, nothing else.
    """
    if not windows:
        return shlex.split(command)
    words = shlex.split(command, posix=False)
    return [w[1:-1] if len(w) > 1 and w[0] == w[-1] and w[0] in "'\"" else w for w in words]


def _run(argv: list[str]) -> str:
    try:
        completed = subprocess.run(  # noqa: S603 - the user's own configured command
            argv, capture_output=True, text=True, timeout=COMMAND_TIMEOUT, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise AuthError(f"credential command {argv[0]!r} failed: {error}") from None
    if completed.returncode != 0:
        detail = completed.stderr.strip().splitlines()[-1:] or [""]
        raise AuthError(
            f"credential command {argv[0]!r} exited {completed.returncode}: {detail[0]}"
        )
    return completed.stdout


def scheme_settings(
    scheme: AuthScheme,
    prefix: str,
    environ: Mapping[str, str],
    configured: Mapping[str, Any] | None = None,
) -> OAuthSettings:
    """Merge OAuth client settings: environment over settings file over generation defaults."""
    base = env_variable(prefix, scheme.name)
    config = dict(configured or {})
    scopes_env = environ.get(f"{base}_SCOPES")
    scopes = config.get("scopes")
    if scopes_env is not None:
        scopes = scopes_env.replace(",", " ").split()
    return OAuthSettings(
        client_id=environ.get(f"{base}_CLIENT_ID") or str(config.get("client_id") or ""),
        client_secret=environ.get(f"{base}_CLIENT_SECRET") or config.get("client_secret"),
        scopes=tuple(str(s) for s in scopes) if isinstance(scopes, list | tuple) else None,
        flow=environ.get(f"{base}_FLOW") or config.get("flow"),
        audience=environ.get(f"{base}_AUDIENCE") or config.get("audience"),
    )


@dataclass(slots=True)
class OAuthClientAuth:
    """OAuth 2.0 client credentials from settings; tokens cached for the process."""

    prefix: str
    environ: Mapping[str, str]
    http: Transport
    configured: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    _cache: dict[str, OAuth2] = field(default_factory=dict)

    def hint(self, scheme: AuthScheme) -> str:
        """Tell a person which variables enable client credentials."""
        if scheme.kind is not AuthKind.OAUTH2:
            return ""
        base = env_variable(self.prefix, scheme.name)
        return f"set {base}_CLIENT_ID and {base}_CLIENT_SECRET"

    def credential(self, scheme: AuthScheme) -> OAuth2 | None:
        """Return a client-credentials authenticator when a secret is configured."""
        if scheme.kind is not AuthKind.OAUTH2:
            return None
        settings = scheme_settings(
            scheme, self.prefix, self.environ, self.configured.get(scheme.name)
        )
        if not settings.client_id or not settings.client_secret:
            return None
        if scheme.name not in self._cache:
            endpoint = TokenEndpoint(self.http)
            grant = grant_for_scheme(scheme, settings, endpoint)
            if grant.interactive:
                return None
            self._cache[scheme.name] = OAuth2(grant, http=self.http, key=scheme.name)
        return self._cache[scheme.name]


@dataclass(frozen=True, slots=True)
class StoredSession:
    """Refresh-only grant for an OAuth session saved by ``auth login``."""

    token_url: str
    client: ClientAuth
    interactive: bool = True

    def fetch(self, endpoint: TokenEndpoint) -> Token:
        """A stored session cannot start over without a person."""
        raise AuthError("the saved session expired and cannot be refreshed: run auth login")


@dataclass(slots=True)
class AskedPassword:
    """Basic credentials whose password is asked for, hidden, when a request first needs it.

    The password stays in memory for this process only, exactly as typed. Telling where
    a credential comes from (``auth status``, ``doctor`` without a request) never asks.
    """

    username: str
    ask: Callable[[str], str] = field(repr=False)
    label: str = "password"
    _password: str | None = field(default=None, repr=False)

    def password(self, scheme: AuthScheme) -> str:
        """Return the password, asking for it the first time."""
        if self._password is None:
            value = self.ask(f"{self.label}: ")
            if not value:
                raise AuthError(f"no password given for {scheme.name}")
            self._password = value
        return self._password

    def authenticate(self, request: HttpRequest, scheme: AuthScheme) -> HttpRequest:
        """Send ``Authorization: Basic`` with the saved username and the asked password."""
        raw = f"{self.username}:{self.password(scheme)}".encode()
        return with_headers(
            request, {"Authorization": "Basic " + base64.b64encode(raw).decode("ascii")}
        )

    @override
    def __repr__(self) -> str:
        """Name the user, never the password."""
        return f"AskedPassword({self.username!r})"


def saved_username(data: Mapping[str, Any] | None) -> str:
    """The username of a basic login saved without its password (else empty)."""
    if not data or data.get("type") != "basic" or data.get("secret"):
        return ""
    username = data.get("username")
    return username if isinstance(username, str) else ""


@dataclass(slots=True)
class StoreAuth:
    """Credentials that ``<program> auth login`` saved in a ``TokenStore``.

    A basic login saved without its password (``{"type": "basic", "username": …}``)
    pairs that username with ``<PREFIX>_<SCHEME>_PASSWORD``, or with ``ask`` (a hidden
    terminal prompt; ``None`` when there is no terminal).
    """

    store: TokenStore
    http: Transport
    login_hint: str = ""
    ask: Callable[[str], str] | None = field(default=None, repr=False)
    prefix: str = ""
    environ: Mapping[str, str] = field(default_factory=dict, repr=False)
    fielded: Collection[str] = ()
    """Custom schemes with declared ``fields``, which ``auth login`` saves."""
    _cache: dict[str, Secret] = field(default_factory=dict)

    def password_variable(self, scheme: AuthScheme) -> str:
        """The variable that supplies the password of a username-only login."""
        return env_variable(self.prefix, scheme.name) + "_PASSWORD"

    def hint(self, scheme: AuthScheme) -> str:
        """Point at the login command."""
        if not self.login_hint:
            return ""
        if scheme.kind is AuthKind.CUSTOM:
            fielded = scheme.name in self.fielded
            return f"run {self.login_hint} --scheme {scheme.name}" if fielded else ""
        username = saved_username(self.store.load(scheme.name))
        if scheme.kind is AuthKind.BASIC and username:
            return (
                f"the password for {username} is not saved: run on a terminal to be asked "
                f"for it, set {self.password_variable(scheme)}, or run {self.login_hint} "
                f"--scheme {scheme.name} --save-secret"
            )
        return f"run {self.login_hint} --scheme {scheme.name}"

    def credential(self, scheme: AuthScheme) -> Secret | None:
        """Return the stored secret, a self-refreshing OAuth session, or an asked password."""
        if scheme.name in self._cache:
            return self._cache[scheme.name]
        data = self.store.load(scheme.name)
        if not data:
            return None
        secret: Secret | None = None
        if data.get("type") == "oauth2" and isinstance(data.get("access_token"), str):
            token_url = str(data.get("token_url") or "")
            client = ClientAuth(str(data.get("client_id") or ""))
            secret = OAuth2(
                StoredSession(token_url, client),
                store=self.store,
                key=scheme.name,
                http=self.http,
                metadata={"token_url": token_url, "client_id": client.client_id},
            )
        elif isinstance(data.get("secret"), str) and data["secret"]:
            username = data.get("username")
            secret = Credential(data["secret"], username if isinstance(username, str) else None)
        elif scheme.kind is AuthKind.BASIC and (username := saved_username(data)):
            secret = self._unsaved_password(scheme, username)
        if secret is not None:
            self._cache[scheme.name] = secret
        return secret

    def _unsaved_password(self, scheme: AuthScheme, username: str) -> Secret | None:
        """Pair a saved username with a password from the environment or a prompt."""
        password = self.environ.get(self.password_variable(scheme))
        if password:
            return Credential(password, username)
        if self.ask is None:
            return None
        return AskedPassword(username, self.ask, f"{scheme.name} password for {username}")


@dataclass(frozen=True, slots=True)
class AuthContext:
    """What an auth plugin factory receives."""

    api: Api
    program: str
    env_prefix: str
    environ: Mapping[str, str]
    store: TokenStore
    http: Transport
    configured: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    """``cli.auth`` per scheme, including declared ``fields``."""

    def fields(self, scheme: str, *, required: bool = True) -> dict[str, str]:
        """Return the declared credential fields of ``scheme`` (see ``credential_fields``).

        With ``required``, a missing field raises ``AuthError`` naming its variable and
        ``auth login``.
        """
        spec = field_specs(self.configured.get(scheme))
        values = credential_fields(scheme, spec, self.env_prefix, self.environ, self.store)
        missing = [n for n, o in spec.items() if n not in values and not o.get("optional")]
        if required and missing:
            names = ", ".join(field_variable(self.env_prefix, scheme, n) for n in missing)
            raise AuthError(
                f"{scheme}: missing {', '.join(missing)}; set {names}, "
                f"or run {self.program} auth login --scheme {scheme}"
            )
        return values

    def session_key(self, scheme: str) -> str:
        """Store key for state a plugin obtains at runtime (e.g. a session cookie).

        ``auth logout`` removes it together with the saved fields.
        """
        return session_key(scheme)


def session_key(scheme: str) -> str:
    """Store key for runtime state an auth plugin caches for ``scheme``."""
    return f"{scheme}.session"


def field_specs(settings: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    """The ``fields`` a scheme declares in ``cli.auth``: ``{name: {secret, optional, help}}``."""
    raw = (settings or {}).get("fields") or {}
    return {str(k): dict(v) if isinstance(v, Mapping) else {} for k, v in raw.items()}


def field_variable(prefix: str, scheme: str, name: str) -> str:
    """``<PREFIX>_<SCHEME>_<FIELD>``."""
    return env_variable(env_variable(prefix, scheme), name)


def credential_fields(
    scheme: str,
    spec: Mapping[str, Mapping[str, Any]],
    prefix: str,
    environ: Mapping[str, str],
    store: TokenStore,
) -> dict[str, str]:
    """Values of declared fields: environment variables first, then ``auth login``'s."""
    data = (store.load(scheme) or {}) if spec else {}
    saved = data.get("fields") if data.get("type") == "fields" else None
    saved = saved if isinstance(saved, dict) else {}
    values: dict[str, str] = {}
    for name in spec:
        value = environ.get(field_variable(prefix, scheme, name)) or saved.get(name)
        if isinstance(value, str) and value:
            values[name] = value
    return values


def load_plugin(spec: str, context: AuthContext) -> AuthProvider:
    """Import ``package.module:attribute`` and build an ``AuthProvider`` from it.

    The attribute may be an ``AuthProvider``, or a callable taking an
    ``AuthContext`` and returning an ``AuthProvider`` or a ``{scheme: secret}``
    mapping (values as accepted by ``StaticAuth``).
    """
    module_name, sep, attribute = spec.partition(":")
    if not sep or not module_name or not attribute:
        raise AuthError(f"auth plugin {spec!r} must look like package.module:factory")
    try:
        target: Any = importlib.import_module(module_name)
        for part in attribute.split("."):
            target = getattr(target, part)
    except (ImportError, AttributeError) as error:
        raise AuthError(f"cannot load auth plugin {spec!r}: {error}") from None
    if callable(getattr(target, "credential", None)) and not isinstance(target, type):
        return target
    if not callable(target):
        raise AuthError(f"auth plugin {spec!r} is neither an AuthProvider nor a factory")
    built = target(context)
    if isinstance(built, Mapping):
        return StaticAuth(built)
    if not callable(getattr(built, "credential", None)):
        raise AuthError(f"auth plugin {spec!r} returned {type(built).__name__}, not a provider")
    return built


def cli_auth(
    api: Api,
    *,
    program: str,
    prefix: str,
    environ: Mapping[str, str],
    store: TokenStore,
    http: Transport,
    plugin: str | None = None,
    configured: Mapping[str, Mapping[str, Any]] | None = None,
    base_url: str = "",
    usernames: Mapping[str, str] | None = None,
    ask: Callable[[str], str] | None = None,
) -> ChainAuth:
    """Build the credential chain every generated CLI uses (see the module docs)."""
    configured = dict(configured or {})
    providers: list[AuthProvider] = []
    if plugin:
        context = AuthContext(api, program, prefix, environ, store, http, configured)
        providers.append(load_plugin(plugin, context))
    for name, spec in configured.items():
        fields = (spec or {}).get("fields") if isinstance(spec, Mapping) else None
        if fields is not None and not isinstance(fields, Mapping):
            raise ConfigError(f"auth.{name}.fields must map field names to settings")
    fielded = {name: tuple(field_specs(spec)) for name, spec in configured.items()}
    fielded = {name: names for name, names in fielded.items() if names}
    browsers = {
        n for n, spec in configured.items() if isinstance(spec, Mapping) and "browser" in spec
    }
    providers += [
        EnvAuth(
            prefix, environ, fields=fielded, served=browsers - set(fielded), plugin=bool(plugin)
        ),
        CommandAuth(prefix, environ),
        OAuthClientAuth(prefix, environ, http, configured),
    ]
    if browsers:
        providers.append(
            BrowserAuth(
                configured,
                store,
                program,
                prefix,
                environ,
                base_url,
                str(getattr(store, "profile", "") or ""),
                usernames=dict(usernames or {}),
            )
        )
    providers.append(
        StoreAuth(
            store,
            http,
            f"{program} auth login",
            ask,
            prefix,
            environ,
            fielded=frozenset(fielded) if plugin else frozenset(),
        )
    )
    return ChainAuth(tuple(providers))


def describe_source(chain: ChainAuth, scheme: AuthScheme) -> str | None:
    """Name the first provider in ``chain`` that has a credential for ``scheme``."""
    for provider in chain.providers:
        try:
            found = provider.credential(scheme)
        except AuthError as error:
            return f"error: {error}"
        if found is not None:
            return _provider_label(provider, scheme)
    return None


def _provider_label(provider: AuthProvider, scheme: AuthScheme) -> str:
    match provider:
        case EnvAuth():
            return f"environment ({provider.variable(scheme)})"
        case CommandAuth():
            return f"command ({provider.variable(scheme)})"
        case OAuthClientAuth():
            return "OAuth client credentials"
        case StoreAuth():
            username = saved_username(provider.store.load(scheme.name))
            if username:
                variable = provider.password_variable(scheme)
                if provider.environ.get(variable):
                    return f"saved username {username} with {variable}"
                return f"saved username {username} (password asked when needed)"
            return f"saved login ({store_location(provider.store, scheme.name)})"
        case BrowserAuth():
            return f"browser session ({store_location(provider.store, scheme.name)})"
        case _:
            pass
    return f"auth plugin ({type(provider).__name__})"


__all__ = [
    "AskedPassword",
    "AuthContext",
    "CommandAuth",
    "OAuthClientAuth",
    "StoreAuth",
    "StoredSession",
    "auth_hint",
    "cli_auth",
    "describe_source",
    "load_plugin",
    "saved_username",
    "scheme_settings",
    "split_command",
]
