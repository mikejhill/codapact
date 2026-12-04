"""Environment variables a generated CLI reserves for its own settings."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from codapact.core.errors import ConfigError
from codapact.core.naming import env_variable
from codapact.model.api import Api, AuthKind


def check_setting_variables(
    api: Api,
    settings: Sequence[str],
    user: str,
    auth: Mapping[str, Any] | None = None,
) -> None:
    """Fail when a credential is read from ``<PREFIX>_<SETTING>``, which ``user`` needs.

    Matches the variable auth reads (``env_variable``: PerSona is _PERSONA, not
    _PER_SONA); basic reads _USERNAME and _PASSWORD after it, custom schemes none. With
    ``auth`` (``cli.auth``), declared credential fields (``<SCHEME>_<FIELD>``) count too.
    """
    for setting in settings:
        wanted = env_variable("X", setting)
        for scheme in api.auth_schemes:
            spec = auth.get(scheme.name) if isinstance(auth, Mapping) else None
            fields = spec.get("fields") if isinstance(spec, Mapping) else None
            for field in fields if isinstance(fields, Mapping) else ():
                if env_variable(env_variable("X", scheme.name), str(field)) == wanted:
                    variable = wanted.replace("X_", "<PREFIX>_", 1)
                    raise ConfigError(
                        f"credential field {scheme.name}.{field} reads {variable}, "
                        f"which {user} uses; rename it"
                    )
            if scheme.kind in (AuthKind.BASIC, AuthKind.CUSTOM):
                continue
            if env_variable("X", scheme.name) == wanted:
                variable = wanted.replace("X_", "<PREFIX>_", 1)
                raise ConfigError(
                    f"auth scheme {scheme.name!r} reads {variable}, which {user} uses; rename it"
                )
