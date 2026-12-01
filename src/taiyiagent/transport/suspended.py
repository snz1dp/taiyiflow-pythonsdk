"""Suspended tool call backfill / query / approval-vote REST clients.

Phase 17.3: logged-in channel — backend ``/api/v1/run/sessions/{sid}/tool-results``,
``/api/v1/run/tool-calls/waiting``, ``/api/v1/run/tool-calls/{run}/{call}`` and
``/api/v1/run/tool-calls/{run}/{call}/decisions``.

Phase 17.6 (decision Q16=A, 2026-12-01): external-system channel —
``POST /api/v1/external/agent-loop/tool-results`` with a per-suspension result
token (``X-Taiyi-Result-Token``) or a service-account Bearer plus the
gateway-injected ``x-app-id``. Production access goes through the gateway's
backend JWT route (BUILD.yaml ``jwt: /taiyi/backend/api``), so every request —
including the result-token channel — must carry a gateway JWT in
``Authorization: Bearer`` to pass the gateway jwtauth plugin; the backend
ignores that identity when the result-token header is present. See
docs/protocol.md. Request/response models are shared with
``SuspendedToolCallClient`` (Java decision D3: independent clients, shared
Submit models).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal
from uuid import uuid4

from ..errors import ConfigurationError, TransportError
from ..models import (
    SuspendedToolResultItem,
    SuspendedToolResultSubmitResult,
    ToolDecisionResult,
    WaitingToolCall,
)
from .rest import RestClient, TokenProvider, path_segment

_SUBMISSION_ID_MAX_LENGTH = 64
_COMMENT_MAX_LENGTH = 2000

#: Backend constant ``X_TAIYI_RESULT_TOKEN_HEADER`` (utils/constants.py).
RESULT_TOKEN_HEADER = "X-Taiyi-Result-Token"  # noqa: S105 - 请求头名称常量，非密钥

_EXTERNAL_SUBMIT_PATH = "/api/v1/external/agent-loop/tool-results"


class SuspendedToolCallClient:
    """Logged-in user operations on suspended tool calls.

    All methods share the agent's authenticated REST client; structured error
    codes (``tool_call_not_found`` / ``tool_call_not_suspended`` /
    ``approval_already_voted`` / ...) surface through ``ApiError.detail_code``.
    """

    def __init__(self, rest: RestClient) -> None:
        self._rest = rest

    async def submit_results(
        self,
        session_id: str,
        tool_results: Sequence[SuspendedToolResultItem],
        *,
        submission_id: str | None = None,
        run_id: str | None = None,
        correlation_id: str | None = None,
    ) -> SuspendedToolResultSubmitResult:
        """Backfill final results for suspended calls (idempotent).

        ``submission_id`` defaults to a fresh UUID; reusing the same id with
        identical content is a no-op on the platform, while the same id with
        different content is rejected. Each item locates its call by either
        ``call_id`` (with item- or request-level ``run_id``) or
        ``correlation_id``.
        """
        if not session_id.strip():
            raise ConfigurationError("session_id is required")
        if not tool_results:
            raise ConfigurationError("tool_results must not be empty")
        for item in tool_results:
            if bool(item.call_id) == bool(item.correlation_id):
                raise ConfigurationError(
                    "Each tool result requires exactly one of call_id or correlation_id"
                )
            if item.success is False and not (item.error and item.error.strip()):
                raise ConfigurationError("error is required when success is false")
        effective_submission_id = submission_id or str(uuid4())
        if not effective_submission_id.strip():
            raise ConfigurationError("submission_id must not be blank")
        if len(effective_submission_id) > _SUBMISSION_ID_MAX_LENGTH:
            raise ConfigurationError(
                f"submission_id must be at most {_SUBMISSION_ID_MAX_LENGTH} characters"
            )
        body: dict[str, Any] = {
            "submission_id": effective_submission_id,
            "tool_results": [item.to_wire() for item in tool_results],
        }
        if run_id:
            body["run_id"] = run_id
        if correlation_id:
            body["correlation_id"] = correlation_id
        response = await self._rest.post(
            f"/api/v1/run/sessions/{path_segment(session_id)}/tool-results",
            body,
        )
        return SuspendedToolResultSubmitResult.model_validate(response)

    async def list_waiting(self, *, limit: int = 50, offset: int = 0) -> list[WaitingToolCall]:
        """List suspended calls the current user may handle (limit 1..200)."""
        if not 1 <= limit <= 200:
            raise ConfigurationError("limit must be between 1 and 200")
        if offset < 0:
            raise ConfigurationError("offset must not be negative")
        response = await self._rest.get(
            "/api/v1/run/tool-calls/waiting",
            params={"limit": limit, "offset": offset},
        )
        if not isinstance(response, list):
            raise TransportError("Waiting tool call response must be an array")
        return [WaitingToolCall.model_validate(item) for item in response]

    async def get(self, run_id: str, call_id: str) -> WaitingToolCall:
        """Fetch one suspended call with its approval rule and tally."""
        response = await self._rest.get(self._call_path(run_id, call_id))
        return WaitingToolCall.model_validate(response)

    async def decide(
        self,
        run_id: str,
        call_id: str,
        decision: Literal["approve", "reject"],
        *,
        comment: str | None = None,
        result: Any = None,
    ) -> ToolDecisionResult:
        """Cast an approval vote (multi-approver quorum).

        Reject requires a non-blank ``comment`` (<=2000 chars) which becomes
        part of the final failure result. ``result`` is only honored by the
        platform for any-mode approvals. Re-voting with the same decision is
        idempotent; changing a vote yields 409 ``approval_already_voted``.
        """
        if decision not in ("approve", "reject"):
            raise ConfigurationError("decision must be approve or reject")
        if decision == "reject":
            if not (comment and comment.strip()):
                raise ConfigurationError("comment is required when rejecting")
        if comment is not None and len(comment) > _COMMENT_MAX_LENGTH:
            raise ConfigurationError(f"comment must be at most {_COMMENT_MAX_LENGTH} characters")
        body: dict[str, Any] = {"decision": decision}
        if comment is not None:
            body["comment"] = comment
        if result is not None:
            body["result"] = result
        response = await self._rest.post(
            self._call_path(run_id, call_id) + "/decisions",
            body,
        )
        return ToolDecisionResult.model_validate(response)

    @staticmethod
    def _call_path(run_id: str, call_id: str) -> str:
        if not run_id.strip() or not call_id.strip():
            raise ConfigurationError("run_id and call_id are required")
        return f"/api/v1/run/tool-calls/{path_segment(run_id)}/{path_segment(call_id)}"


def _validate_external_items(tool_results: Sequence[SuspendedToolResultItem]) -> None:
    if not tool_results:
        raise ConfigurationError("tool_results must not be empty")
    for item in tool_results:
        if bool(item.call_id) == bool(item.correlation_id):
            raise ConfigurationError(
                "Each tool result requires exactly one of call_id or correlation_id"
            )
        if item.success is False and not (item.error and item.error.strip()):
            raise ConfigurationError("error is required when success is false")


def _external_submit_body(
    tool_results: Sequence[SuspendedToolResultItem],
    submission_id: str,
    run_id: str | None,
    correlation_id: str | None,
) -> dict[str, Any]:
    # Unlike the logged-in channel, submission_id is required and never
    # auto-generated: external retries must reuse the same idempotency key
    # (Java SubmitRequest semantics).
    if not submission_id.strip():
        raise ConfigurationError("submission_id is required")
    if len(submission_id.strip()) > _SUBMISSION_ID_MAX_LENGTH:
        raise ConfigurationError(
            f"submission_id must be at most {_SUBMISSION_ID_MAX_LENGTH} characters"
        )
    _validate_external_items(tool_results)
    body: dict[str, Any] = {
        "submission_id": submission_id.strip(),
        "tool_results": [item.to_wire() for item in tool_results],
    }
    if run_id and run_id.strip():
        body["run_id"] = run_id.strip()
    if correlation_id and correlation_id.strip():
        body["correlation_id"] = correlation_id.strip()
    return body


class ExternalToolResultClient:
    """External-system channel for submitting final results of suspended calls.

    ``POST /api/v1/external/agent-loop/tool-results``; the backend accepts either
    a per-suspension result token in the ``X-Taiyi-Result-Token`` header
    (compared against the sha256 recorded at suspend time) or a service-account
    Bearer plus the gateway-injected ``x-app-id`` (app_code must equal the
    account username and the app must be enabled; only flows owned by that app
    may be handled).

    The credential provider supplies the gateway JWT for the backend JWT route
    (transport-level auth, ignored by the backend when the result-token header
    is present) or the service-account Bearer. Without a credential the call
    fails fast — anonymous requests are rejected by the gateway jwtauth plugin
    before reaching the backend. The result token is a one-shot secret passed
    per call; it never enters the credential provider, logs, exception text or
    workspace. Structured error codes (``result_token_invalid`` /
    ``agent_loop_submit_rejected`` / ...) surface through ``ApiError.detail_code``.
    """

    def __init__(
        self,
        base_url: str,
        credential: TokenProvider | None = None,
        *,
        timeout: float = 30.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._credential = credential
        self._timeout = timeout
        self._rest: RestClient | None = None

    async def submit_with_result_token(
        self,
        tool_results: Sequence[SuspendedToolResultItem],
        *,
        submission_id: str,
        result_token: str,
        run_id: str | None = None,
        correlation_id: str | None = None,
    ) -> SuspendedToolResultSubmitResult:
        """Submit with the tool provider's result token.

        The token travels only in the per-request header; a wrong token yields
        401 ``result_token_invalid``. The configured credential provides the
        gateway JWT (transport-level auth). ``submission_id`` must be reused
        across retries of the same logical submission.
        """
        if not (result_token and result_token.strip()):
            raise ConfigurationError("result_token is required")
        body = _external_submit_body(tool_results, submission_id, run_id, correlation_id)
        rest = self._authenticated_rest("Gateway JWT credential is not configured")
        response = await rest.request(
            "POST",
            _EXTERNAL_SUBMIT_PATH,
            json=body,
            headers={RESULT_TOKEN_HEADER: result_token.strip()},
        )
        return SuspendedToolResultSubmitResult.model_validate(response)

    async def submit_as_service_account(
        self,
        tool_results: Sequence[SuspendedToolResultItem],
        *,
        submission_id: str,
        run_id: str | None = None,
        correlation_id: str | None = None,
    ) -> SuspendedToolResultSubmitResult:
        """Submit as a service account.

        The configured credential provides the service-account Bearer and the
        gateway injects ``x-app-id``. Without a valid gateway identity the
        backend answers 401 (服务账号或结果令牌无效).
        """
        body = _external_submit_body(tool_results, submission_id, run_id, correlation_id)
        rest = self._authenticated_rest("Service-account credential is not configured")
        response = await rest.post(_EXTERNAL_SUBMIT_PATH, body)
        return SuspendedToolResultSubmitResult.model_validate(response)

    def _authenticated_rest(self, missing_message: str) -> RestClient:
        credential = self._credential() if self._credential is not None else ""
        if not credential.strip():
            raise ConfigurationError(missing_message)
        if self._rest is None:
            # Lazy construction: the provider is consulted per call (fresh JWT
            # snapshots), while the underlying HTTP client is reused. No SSO
            # on_unauthorized chain here — external credential refresh belongs
            # to the provider itself.
            self._rest = RestClient(
                self._base_url,
                access_token=self._credential,
                timeout=self._timeout,
            )
        return self._rest

    async def aclose(self) -> None:
        if self._rest is not None:
            await self._rest.aclose()
            self._rest = None

    def __repr__(self) -> str:
        # Never expose credentials or tokens.
        return f"ExternalToolResultClient(path={_EXTERNAL_SUBMIT_PATH!r})"
