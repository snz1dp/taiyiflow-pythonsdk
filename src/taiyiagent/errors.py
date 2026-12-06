from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

# Machine-readable refusal code on selected backend HTTP errors (utils/constants.py).
FLOW_ERROR_CODE_HEADER = "x-taiyiflow-error-code"

# Key/value style secrets: query parameters, header lines and bare assignments.
# Optional quotes around the separator let JSON bodies ("api_key": "…") match;
# the value class excludes quotes so the closing quote survives redaction.
_SENSITIVE = re.compile(
    r"(?i)(__TOKEN__=|authorization\s*[:=]\s*(?:bearer|basic)\s+"
    r"|(?:api[_-]?key|access[_-]?token|persistent[_-]?token|result[_-]?token)"
    r"[\"']?\s*[:=]\s*[\"']?)"
    r"[^\s&;,\"']+"
)

# Credentials embedded in URL userinfo: scheme://user:password@host.
_URL_USERINFO = re.compile(r"(?i)([a-z][a-z0-9+.-]*://)[^\s/?#@]+@")


def redact(value: object) -> str:
    text = _SENSITIVE.sub(lambda match: match.group(1) + "***", str(value))
    return _URL_USERINFO.sub(r"\1***@", text)


def _header(headers: Mapping[str, str] | None, name: str) -> str | None:
    if headers is None:
        return None
    for key, value in headers.items():
        if key.lower() == name and value.strip():
            return value.strip()
    return None


class TaiyiFlowError(Exception):
    def __init__(self, message: str = "") -> None:
        super().__init__(redact(message))


class ConfigurationError(TaiyiFlowError, ValueError):
    pass


class TransportError(TaiyiFlowError):
    pass


class ProtocolError(TaiyiFlowError):
    pass


class AuthenticationError(TransportError):
    pass


class LicenseError(TransportError):
    """Platform authorization refusal; never retried or recovered automatically."""

    def __init__(self, message: str = "", *, code: str, detail: Any = None) -> None:
        self.code = code
        self.detail = detail
        super().__init__(message)


# Backend license-guard constants (settings/utils.py): the REST/SSE 403 detail is a plain
# string without a structured code, so exact-equality against these backend constants is
# the only stable signal (mirrors Java LicenseExpiredException.isLicenseDetail).
LICENSE_EXPIRED_DETAIL = "产品服务授权已到期，请联系厂商购买授权"
LICENSE_NOT_STARTED_DETAIL = "产品服务授权尚未生效，请核对授权开始时间"


def is_license_detail(detail: Any) -> bool:
    """True when a REST/SSE 403 detail exactly matches a backend license-guard constant."""
    return isinstance(detail, str) and detail in (
        LICENSE_EXPIRED_DETAIL,
        LICENSE_NOT_STARTED_DETAIL,
    )


def license_error_from_close_reason(reason: str | None) -> LicenseExpiredError | None:
    """Detect a license refusal embedded in a WS close reason (close 4003 fallback)."""
    if not reason:
        return None
    if LICENSE_EXPIRED_DETAIL in reason:
        return LicenseExpiredError(LICENSE_EXPIRED_DETAIL, detail=reason)
    if LICENSE_NOT_STARTED_DETAIL in reason:
        return LicenseExpiredError(LICENSE_NOT_STARTED_DETAIL, detail=reason)
    return None


class LicenseExpiredError(LicenseError):
    def __init__(self, message: str = "", *, detail: Any = None) -> None:
        super().__init__(message, code="license_expired", detail=detail)


class LicenseTerminalLimitError(LicenseError):
    def __init__(self, message: str = "", *, detail: Any = None) -> None:
        super().__init__(message, code="license_terminal_limit", detail=detail)


class ApiError(TransportError):
    def __init__(
        self,
        status_code: int,
        detail: Any = None,
        *,
        method: str | None = None,
        path: str | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self.detail = detail
        self.method = method
        self.path = path
        self.error_code = _header(headers, FLOW_ERROR_CODE_HEADER)
        location = f" for {method} {path}" if method and path else ""
        super().__init__(f"REST error {status_code}{location}")

    @property
    def detail_code(self) -> str | None:
        if isinstance(self.detail, str):
            return self.detail
        if isinstance(self.detail, dict):
            code = self.detail.get("code", self.detail.get("detail"))
            return code if isinstance(code, str) else None
        return None


class SessionClosedError(TaiyiFlowError):
    pass


class SessionConflictError(TaiyiFlowError):
    pass


class ToolExecutionError(TaiyiFlowError):
    pass


class ApprovalTimeoutError(ToolExecutionError):
    pass


class RecoveryError(TaiyiFlowError):
    pass


class OutboxError(RecoveryError):
    pass


class ReportConflictError(RecoveryError):
    pass
