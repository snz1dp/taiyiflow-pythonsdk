"""Read-only login-page classification (AT-B), mirroring Electron isLoginRedirectUrl."""

from __future__ import annotations

from collections.abc import Sequence
from urllib.parse import SplitResult, urlsplit

_HEURISTIC_SEGMENTS = ("/login", "/signin", "/logout")


def is_login_gate(
    url: str | None,
    declared_patterns: Sequence[str] = (),
    sso_login_url: str | None = None,
) -> bool:
    """Classify a page URL; DOM probing is desktop-panel specific and intentionally absent."""
    if not url or not url.strip() or url == "about:blank":
        return False
    try:
        parsed = urlsplit(url)
        _port(parsed)
    except ValueError:
        return False
    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    # The SSO login flow itself (one-time ticket) must never be flagged.
    if _has_ticket_parameter(parsed.query):
        return False
    path_and_hash = parsed.path + (f"#{parsed.fragment}" if parsed.fragment else "")

    # Declared patterns win and disable the fallback heuristics.
    patterns = [pattern for pattern in declared_patterns if pattern and pattern.strip()]
    if patterns:
        return any(pattern in path_and_hash for pattern in patterns)

    if sso_login_url and sso_login_url.strip():
        try:
            login = urlsplit(sso_login_url)
            _port(login)
        except ValueError:
            login = None
        if (
            login is not None
            and login.hostname is not None
            and _origin(parsed) == _origin(login)
            and _normalized_path(parsed) == _normalized_path(login)
        ):
            return True

    return any(segment in parsed.path.lower() for segment in _HEURISTIC_SEGMENTS)


def _has_ticket_parameter(query: str) -> bool:
    return any(pair.split("=", 1)[0] == "ticket" for pair in query.split("&") if query)


def _port(uri: SplitResult) -> int | None:
    return uri.port


def _origin(uri: SplitResult) -> tuple[str, str, int]:
    scheme = uri.scheme.lower()
    port = _port(uri)
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, (uri.hostname or "").lower(), port


def _normalized_path(uri: SplitResult) -> str:
    path = uri.path or "/"
    return path[:-1] if len(path) > 1 and path.endswith("/") else path
