from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Protocol

from ..errors import ToolExecutionError, redact
from ..hooks import PermissionDecision, PermissionHook, PermissionPolicy, PermissionResult
from ..models import ToolCall, WaitingToolCall
from ..security import PermissionGate, PermissionSettings
from ..tools.approval import ApprovalSuspended
from .config import ApprovalChannel

log = logging.getLogger(__name__)

# The policy gate is automated and must not block a tool dispatch forever if a custom policy
# never completes; human approval waits happen on approval_handler below.
_POLICY_EVALUATE_TIMEOUT = 30.0

SupportSuspend = Callable[[], Awaitable[bool]]

# 挂起记录只在进程内记住；超过上限时丢弃最早的记录，避免长期运行无限增长
_MAX_FORWARDED = 1000
_APPROVED_STATUS = "success"
_WAITING_STATUS = "waiting"
_ARGUMENTS_PREVIEW_LIMIT = 500


class SuspendedCallLookup(Protocol):
    async def get(self, run_id: str, call_id: str) -> WaitingToolCall: ...


class ApprovalAudit(Protocol):
    def record(
        self,
        session_id: str,
        tool_call: ToolCall,
        decision: PermissionDecision,
    ) -> Awaitable[None] | None: ...


class DesktopApprovalForwarder:
    """没有配置审批 handler 时，把需要确认的工具调用挂起，交给桌面端审批面板处理。

    挂起后平台暂停本次运行；用户在桌面端批准后平台续跑，模型会重新发起同一个工具调用，
    此时查到之前挂起的那次调用已通过，就放行这一次。驳回或过期则视为新的申请，再次挂起。
    """

    def __init__(
        self, support_suspend: SupportSuspend, suspended_calls: SuspendedCallLookup
    ) -> None:
        self._support_suspend = support_suspend
        self._suspended_calls = suspended_calls
        self._forwarded: dict[tuple[str, str], tuple[str, str]] = {}

    async def support_suspend(self) -> bool:
        try:
            return await self._support_suspend()
        except asyncio.CancelledError:
            raise
        except Exception:
            return False

    async def evaluate(
        self, session_id: str, tool_call: ToolCall, reason: str | None
    ) -> PermissionResult:
        key = (session_id, _call_fingerprint(tool_call))
        previous = self._forwarded.get(key)
        if previous is not None:
            status = await self._status(*previous)
            if status == _APPROVED_STATUS:
                del self._forwarded[key]
                return PermissionResult(
                    PermissionDecision.ALLOW, "Approved in the desktop approval panel"
                )
            if status == _WAITING_STATUS:
                return PermissionResult(
                    PermissionDecision.DENY,
                    "Approval is still pending in the desktop approval panel",
                )
            del self._forwarded[key]
        if not await self.support_suspend():
            raise ToolExecutionError(
                "Platform approval is unavailable; configure a platform-backed approval handler"
            )
        self._forwarded[key] = (str(tool_call.run_id or ""), tool_call.id)
        while len(self._forwarded) > _MAX_FORWARDED:
            del self._forwarded[next(iter(self._forwarded))]
        raise ApprovalSuspended(response=_describe(tool_call, reason))

    async def _status(self, run_id: str, call_id: str) -> str:
        if not run_id or not call_id:
            return ""
        try:
            return str((await self._suspended_calls.get(run_id, call_id)).status or "")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("Could not read approval status of tool call %s: %s", call_id, redact(exc))
            return ""


def _call_fingerprint(tool_call: ToolCall) -> str:
    arguments: object = tool_call.arguments
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            pass
    return json.dumps(
        [tool_call.name, arguments],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def _describe(tool_call: ToolCall, reason: str | None) -> str:
    text = f"后台助理申请执行「{tool_call.name}」，批准后才会执行该操作。"
    if tool_call.arguments is not None:
        preview = redact(json.dumps(tool_call.arguments, ensure_ascii=False, default=str))
        if len(preview) > _ARGUMENTS_PREVIEW_LIMIT:
            preview = preview[:_ARGUMENTS_PREVIEW_LIMIT] + "…"
        text += f"\n参数：{preview}"
    if reason:
        text += f"\n原因：{reason}"
    return text


class WorkerApprovalHook(PermissionHook):
    def __init__(
        self,
        policy: PermissionPolicy | PermissionHook,
        channel: ApprovalChannel,
        *,
        approval_handler: PermissionHook | None = None,
        approval_audit: ApprovalAudit | None = None,
        approval_forwarder: DesktopApprovalForwarder | None = None,
    ) -> None:
        self._policy: PermissionHook = (
            PermissionGate(PermissionSettings(policy=policy))
            if isinstance(policy, PermissionPolicy)
            else policy
        )
        self._channel = channel
        self._approval_handler = approval_handler
        self._approval_audit = approval_audit
        self._approval_forwarder = approval_forwarder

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
            if (
                self._channel is ApprovalChannel.PLATFORM
                and self._approval_forwarder is not None
            ):
                return await self._approval_forwarder.evaluate(
                    session_id, tool_call, policy_result.reason
                )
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
