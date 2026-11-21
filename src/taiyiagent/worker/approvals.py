from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from typing import Protocol

from ..errors import ToolExecutionError
from ..hooks import PermissionDecision, PermissionHook, PermissionPolicy, PermissionResult
from ..models import ToolCall
from ..security import PermissionGate, PermissionSettings
from .config import ApprovalChannel

# The policy gate is automated and must not block a tool dispatch forever if a custom policy
# never completes; human approval waits happen on approval_handler below.
_POLICY_EVALUATE_TIMEOUT = 30.0


class ApprovalAudit(Protocol):
    def record(
        self,
        session_id: str,
        tool_call: ToolCall,
        decision: PermissionDecision,
    ) -> Awaitable[None] | None: ...


class WorkerApprovalHook(PermissionHook):
    def __init__(
        self,
        policy: PermissionPolicy | PermissionHook,
        channel: ApprovalChannel,
        *,
        approval_handler: PermissionHook | None = None,
        approval_audit: ApprovalAudit | None = None,
    ) -> None:
        self._policy: PermissionHook = (
            PermissionGate(PermissionSettings(policy=policy))
            if isinstance(policy, PermissionPolicy)
            else policy
        )
        self._channel = channel
        self._approval_handler = approval_handler
        self._approval_audit = approval_audit

    async def on_permission(self, session_id: str, tool_call: ToolCall) -> PermissionDecision:
        return (await self.evaluate(session_id, tool_call)).decision

    async def evaluate(self, session_id: str, tool_call: ToolCall) -> PermissionResult:
        try:
            policy_result = await asyncio.wait_for(
                self._policy.evaluate(session_id, tool_call), _POLICY_EVALUATE_TIMEOUT
            )
        except TimeoutError as exc:
            raise ToolExecutionError(
                f"Permission policy evaluation timed out after {int(_POLICY_EVALUATE_TIMEOUT)}s"
            ) from exc
        if policy_result.decision is not PermissionDecision.ASK:
            return policy_result
        if self._approval_handler is None:
            message = (
                "Platform approval is unavailable; configure a platform-backed approval handler"
                if self._channel is ApprovalChannel.PLATFORM
                else "Local approval callback is not configured"
            )
            raise ToolExecutionError(message)
        if self._channel is ApprovalChannel.LOCAL and self._approval_audit is None:
            raise ToolExecutionError("Local approval decisions require a platform approval audit")
        result = await self._approval_handler.evaluate(session_id, tool_call)
        if result.decision is PermissionDecision.ASK:
            raise ToolExecutionError("Approval handler must return ALLOW or DENY")
        if self._channel is ApprovalChannel.LOCAL:
            assert self._approval_audit is not None
            audit = self._approval_audit.record(session_id, tool_call, result.decision)
            if audit is not None:
                await audit
        return result
