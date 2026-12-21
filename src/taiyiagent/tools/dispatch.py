from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING

from ..errors import redact
from ..hooks import (
    PermissionDecision,
    PermissionHook,
    PermissionPolicy,
    PermissionResult,
    ToolExecutionHook,
    maybe_await,
)
from ..models import ToolCall, ToolResult
from ..plugins.manager import PluginManager, ToolExecutionContext
from .approval import Approval, ApprovalBroker, ApprovalSuspended

if TYPE_CHECKING:
    from ..otel import OtelIntegration

log = logging.getLogger(__name__)


class ToolDispatcher:
    def __init__(
        self,
        plugins: PluginManager,
        *,
        permission_policy: PermissionPolicy = PermissionPolicy.CONFIRM,
        permission_hook: PermissionHook | None = None,
        permission_timeout: float = 300.0,
        approval_broker: ApprovalBroker | None = None,
    ) -> None:
        if permission_timeout < 0:
            raise ValueError("permission_timeout must be non-negative")
        self.plugins = plugins
        self.permission_policy = permission_policy
        self.permission_hook = permission_hook
        self.permission_timeout = permission_timeout
        self.approvals = approval_broker or ApprovalBroker()
        # Optional OpenTelemetry wiring (taiyiagent.otel.setup); core never imports otel.
        self._otel: OtelIntegration | None = None

    async def dispatch(
        self,
        context: ToolExecutionContext,
        call: ToolCall,
        *,
        tool_hooks: list[ToolExecutionHook] | None = None,
        permission_hooks: list[PermissionHook] | None = None,
        pre_approved: bool = False,
    ) -> ToolResult:
        otel = self._otel
        if otel is None:
            return await self._dispatch(context, call, tool_hooks, permission_hooks, pre_approved)
        span = otel.begin_tool(call)
        started = time.monotonic()
        result: ToolResult | None = None
        error: BaseException | None = None
        try:
            result = await self._dispatch(context, call, tool_hooks, permission_hooks, pre_approved)
            return result
        except asyncio.CancelledError as exc:
            error = exc
            raise
        except Exception as exc:
            error = exc
            raise
        finally:
            otel.end_tool(span, call, result, (time.monotonic() - started) * 1000.0, error)

    async def _dispatch(
        self,
        context: ToolExecutionContext,
        call: ToolCall,
        tool_hooks: list[ToolExecutionHook] | None = None,
        permission_hooks: list[PermissionHook] | None = None,
        pre_approved: bool = False,
    ) -> ToolResult:
        tool_hooks = tool_hooks or []
        permission_hooks = permission_hooks or []
        if context.allowed_tools is not None and not _capability_allows(
            context.allowed_tools, call.name
        ):
            return ToolResult.fail(call.id, "Tool is not present in the capability snapshot")
        if context.request_mode in {"ask", "plan"} and PermissionPolicy.is_mutating(call.name):
            return ToolResult.fail(
                call.id, f"Mutating tools are disabled in {context.request_mode} mode"
            )

        try:
            decision = await self._check_permission(
                context.session_id, call, permission_hooks, pre_approved
            )
        except ApprovalSuspended as suspended:
            return ToolResult.suspended(
                call.id,
                result=suspended.result,
                response=suspended.response,
                deadline=suspended.deadline,
            )
        if decision.decision is PermissionDecision.DENY:
            return ToolResult.fail(call.id, decision.reason or "Permission denied")

        current = call
        for hook in tool_hooks:
            try:
                modified = await maybe_await(hook.before(context.session_id, current))
                if modified is None:
                    return ToolResult.fail(call.id, "Tool call cancelled by before hook")
                current = modified
            except Exception as exc:
                return ToolResult.fail(call.id, f"Before hook failed: {redact(exc)}")

        result: ToolResult | None = None
        for hook in tool_hooks:
            try:
                result = await maybe_await(hook.takeover(context.session_id, current))
                if result is not None:
                    break
            except Exception as exc:
                return ToolResult.fail(call.id, f"Takeover hook failed: {redact(exc)}")
        if result is None:
            result = await self.plugins.execute(context, current)

        for hook in tool_hooks:
            try:
                modified_result = await maybe_await(hook.after(context.session_id, current, result))
                if modified_result is not None:
                    result = modified_result
            except Exception:
                log.exception("Tool after hook failed")
        return result

    async def _check_permission(
        self,
        session_id: str,
        call: ToolCall,
        hooks: list[PermissionHook],
        pre_approved: bool = False,
    ) -> Approval:
        if self.permission_hook is None:
            approval = await self._apply_decision(
                session_id,
                call,
                PermissionResult(self.permission_policy.decide(call)),
                pre_approved,
            )
            if approval.decision is PermissionDecision.DENY:
                return approval
        hooks = ([self.permission_hook] if self.permission_hook is not None else []) + hooks
        for hook in hooks:
            try:
                raw_decision = maybe_await(hook.evaluate(session_id, call))
                if self.permission_timeout > 0:
                    decision = await asyncio.wait_for(raw_decision, self.permission_timeout)
                else:
                    decision = await raw_decision
            except TimeoutError:
                return Approval(
                    PermissionDecision.DENY,
                    _confirmation_timeout_message(call.name, self.permission_timeout),
                )
            except ApprovalSuspended:
                raise
            except Exception as exc:
                return Approval(PermissionDecision.DENY, f"Permission check failed: {redact(exc)}")
            approval = await self._apply_decision(session_id, call, decision, pre_approved)
            if approval.decision is PermissionDecision.DENY:
                return approval
        return Approval(PermissionDecision.ALLOW)

    async def _apply_decision(
        self,
        session_id: str,
        call: ToolCall,
        decision: PermissionResult,
        pre_approved: bool = False,
    ) -> Approval:
        if decision.decision is PermissionDecision.DENY:
            return Approval(PermissionDecision.DENY, decision.reason or "Permission denied by hook")
        # A pre-approved call (a code mode script's own call, already gated by the
        # outer run_code permission) skips the user prompt; DENY still applies.
        if decision.decision is PermissionDecision.ALLOW or pre_approved:
            return Approval(PermissionDecision.ALLOW)
        try:
            return await self.approvals.wait_for(session_id, call.id, self.permission_timeout)
        except TimeoutError:
            return Approval(
                PermissionDecision.DENY,
                _confirmation_timeout_message(call.name, self.permission_timeout),
            )
        except Exception as exc:
            return Approval(PermissionDecision.DENY, redact(exc))


def _capability_allows(allowed_tools: frozenset[str], tool_name: str) -> bool:
    """Java ToolDispatcher.capabilityAllows parity: the backend dispatches
    client tools with the bare local name while the capability snapshot may
    carry the client form ``c_local_{name}``; accept either spelling."""
    if tool_name in allowed_tools:
        return True
    return f"c_local_{tool_name}" in allowed_tools


def _confirmation_timeout_message(tool_name: str, timeout: float) -> str:
    seconds = int(timeout)
    waited = f"{seconds} 秒" if seconds > 0 else f"{int(timeout * 1000)} 毫秒"
    return (
        f"工具 {tool_name} 的执行确认已超时（等待用户确认超过 {waited}），用户未及时响应。"
        "请尝试其他不需要用户确认的方案，或在用户在线时重新尝试。"
    )
