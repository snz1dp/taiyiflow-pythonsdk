"""Suspended tool call backfill / query / approval-vote REST client (Phase 17.3).

Protocol authority: backend ``/api/v1/run/sessions/{sid}/tool-results``,
``/api/v1/run/tool-calls/waiting``, ``/api/v1/run/tool-calls/{run}/{call}`` and
``/api/v1/run/tool-calls/{run}/{call}/decisions``. The external-system entry
(``/external/agent-loop/tool-results`` with ``x-app-id`` / result-token auth)
is intentionally not wrapped here (decision Q16=B); see docs/protocol.md.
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
from .rest import RestClient, path_segment

_SUBMISSION_ID_MAX_LENGTH = 64
_COMMENT_MAX_LENGTH = 2000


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
