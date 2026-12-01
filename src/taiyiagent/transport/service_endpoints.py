"""Gateway channel address derivation (Phase 17.7, Java c396989 parity).

The platform gateway exposes the same backend under two ingress routes
(backend BUILD.yaml):

- user channel — ``sso: /taiyi/composer/api``, authenticated with the
  composer SSO accessToken;
- service channel — ``jwt: /taiyi/backend/api``, authenticated with a
  gateway JWT (or a service-account Bearer behind the Dashserv gateway).

Both routes strip-path to ``/api``, so SDK base URLs are
``origin + /taiyi/composer`` and ``origin + /taiyi/backend`` respectively.

When no explicit service base URL is configured, it is derived from the user
base URL by replacing a trailing ``/taiyi/composer`` segment with
``/taiyi/backend``. Any other base URL (e.g. a direct backend address without
a gateway) is reused unchanged — both channels then share the same address.
"""

from __future__ import annotations

USER_PREFIX = "/taiyi/composer"
SERVICE_PREFIX = "/taiyi/backend"


def resolve_service_base_url(
    user_base_url: str, explicit_service_base_url: str | None = None
) -> str:
    """Resolve the service-channel base URL.

    An explicit (non-blank) value always wins; otherwise derive from
    ``user_base_url``. Trailing slashes are normalized away. Only the exact
    trailing segment is replaced — occurrences of the prefix elsewhere in
    the URL are never touched.
    """
    if explicit_service_base_url is not None and explicit_service_base_url.strip():
        return explicit_service_base_url.rstrip("/")
    normalized = user_base_url.rstrip("/")
    if normalized.endswith(USER_PREFIX):
        return normalized[: -len(USER_PREFIX)] + SERVICE_PREFIX
    return normalized
