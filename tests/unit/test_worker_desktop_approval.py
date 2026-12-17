"""Worker 没有配置审批 handler 时，把需要确认的工具调用挂起交给桌面端审批。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from taiyiagent import (
    PermissionDecision,
    PermissionHook,
    PermissionPolicy,
    PermissionResult,
    ToolCall,
    ToolExecutionContext,
    ToolResult,
    WaitingToolCall,
)
from taiyiagent.errors import ToolExecutionError
from taiyiagent.plugins import PluginManager
from taiyiagent.tools import ToolDispatcher
from taiyiagent.tools.approval import ApprovalSuspended
from taiyiagent.worker import DigitalWorker, WorkerAuth, WorkerIdentity
from taiyiagent.worker.approvals import DesktopApprovalForwarder, WorkerApprovalHook
from taiyiagent.worker.config import ApprovalChannel

from .test_worker_runtime import IdentityValidator, Reporter


class FakeSuspendedCalls:
    def __init__(
        self, statuses: dict[str, str] | None = None, error: Exception | None = None
    ) -> None:
        self.statuses = statuses or {}
        self.lookups: list[tuple[str, str]] = []
        self.error = error

    async def get(self, run_id: str, call_id: str) -> WaitingToolCall:
        self.lookups.append((run_id, call_id))
        if self.error is not None:
            raise self.error
        return WaitingToolCall(call_id=call_id, status=self.statuses[call_id])


def forwarder(
    lookup: FakeSuspendedCalls, *, supported: bool = True
) -> DesktopApprovalForwarder:
    async def support_suspend() -> bool:
        return supported

    return DesktopApprovalForwarder(support_suspend, lookup)


def shell_call(call_id: str, command: object = "rm -rf build", run_id: str = "run-1") -> ToolCall:
    return ToolCall(id=call_id, name="shell", arguments={"command": command}, run_id=run_id)


@pytest.mark.asyncio
async def test_ask_without_handler_suspends_and_passes_the_identical_call_once() -> None:
    lookup = FakeSuspendedCalls()
    hook = WorkerApprovalHook(
        PermissionPolicy.CONFIRM, ApprovalChannel.PLATFORM, approval_forwarder=forwarder(lookup)
    )
    plugins = PluginManager()
    executed = 0

    async def shell(_context: ToolExecutionContext, tool_call: ToolCall) -> ToolResult:
        nonlocal executed
        executed += 1
        return ToolResult.ok(tool_call.id, "done")

    plugins.register("shell", shell)
    dispatcher = ToolDispatcher(plugins, permission_hook=hook)
    context = ToolExecutionContext(session_id="s-1")

    first = await dispatcher.dispatch(context, shell_call("call-1"))
    assert first.is_suspend
    assert first.success is None
    assert first.suspend is not None
    assert "「shell」" in (first.suspend.response or "")
    assert "rm -rf build" in (first.suspend.response or "")
    assert executed == 0

    # 桌面端批准后模型重发同一个调用：放行一次
    lookup.statuses["call-1"] = "success"
    second = await dispatcher.dispatch(context, shell_call("call-2"))
    assert second.success is True
    assert second.result == "done"
    assert executed == 1
    assert lookup.lookups == [("run-1", "call-1")]

    # 只放行一次：之后同样的调用要重新审批
    third = await dispatcher.dispatch(context, shell_call("call-3"))
    assert third.is_suspend
    assert executed == 1


@pytest.mark.asyncio
async def test_rejected_approval_is_asked_again_and_pending_approval_denies_the_call() -> None:
    lookup = FakeSuspendedCalls({"call-1": "error"})
    hook = WorkerApprovalHook(
        PermissionPolicy.CONFIRM, ApprovalChannel.PLATFORM, approval_forwarder=forwarder(lookup)
    )

    with pytest.raises(ApprovalSuspended):
        await hook.evaluate("s-1", shell_call("call-1"))
    with pytest.raises(ApprovalSuspended):
        await hook.evaluate("s-1", shell_call("call-2"))
    assert lookup.lookups == [("run-1", "call-1")]

    lookup.statuses["call-2"] = "waiting"
    result = await hook.evaluate("s-1", shell_call("call-3"))
    assert result.decision is PermissionDecision.DENY
    assert result.reason == "Approval is still pending in the desktop approval panel"

    dispatcher = ToolDispatcher(PluginManager(), permission_hook=hook)
    result = await dispatcher.dispatch(
        ToolExecutionContext(session_id="s-1"), shell_call("call-4")
    )
    assert result.error == "Approval is still pending in the desktop approval panel"


@pytest.mark.asyncio
async def test_unreadable_approval_status_is_asked_again() -> None:
    lookup = FakeSuspendedCalls(error=RuntimeError("network down"))
    hook = WorkerApprovalHook(
        PermissionPolicy.CONFIRM, ApprovalChannel.PLATFORM, approval_forwarder=forwarder(lookup)
    )
    with pytest.raises(ApprovalSuspended):
        await hook.evaluate("s-1", shell_call("call-1"))
    with pytest.raises(ApprovalSuspended):
        await hook.evaluate("s-1", shell_call("call-2"))
    assert lookup.lookups == [("run-1", "call-1")]


@pytest.mark.asyncio
async def test_forwarding_falls_back_to_unavailable_when_platform_cannot_suspend() -> None:
    hook = WorkerApprovalHook(
        PermissionPolicy.CONFIRM,
        ApprovalChannel.PLATFORM,
        approval_forwarder=forwarder(FakeSuspendedCalls(), supported=False),
    )
    with pytest.raises(ToolExecutionError, match="Platform approval"):
        await hook.evaluate("s-1", shell_call("call-1"))


@pytest.mark.asyncio
async def test_forwarding_distinguishes_calls_by_arguments_and_session() -> None:
    lookup = FakeSuspendedCalls()
    forwarded = forwarder(lookup)
    hook = WorkerApprovalHook(
        PermissionPolicy.CONFIRM, ApprovalChannel.PLATFORM, approval_forwarder=forwarded
    )
    for session_id, command in [("s-1", "ls"), ("s-2", "ls"), ("s-1", "ls -a")]:
        with pytest.raises(ApprovalSuspended):
            await hook.evaluate(session_id, shell_call("tc-1", command))
    assert len(forwarded._forwarded) == 3

    # 参数的键顺序不同、或参数以 JSON 字符串给出，视为同一个调用
    lookup.statuses["tc-1"] = "success"
    call = ToolCall(
        id="tc-2",
        name="shell",
        arguments='{"command": "ls"}',
        run_id="run-1",
    )
    assert (await hook.evaluate("s-1", call)).decision is PermissionDecision.ALLOW


@pytest.mark.asyncio
async def test_configured_handler_still_wins_over_forwarding() -> None:
    class Allow(PermissionHook):
        async def evaluate(self, session_id: str, tool_call: ToolCall) -> PermissionResult:
            return PermissionResult(PermissionDecision.ALLOW)

    lookup = FakeSuspendedCalls()
    hook = WorkerApprovalHook(
        PermissionPolicy.CONFIRM,
        ApprovalChannel.PLATFORM,
        approval_handler=Allow(),
        approval_forwarder=forwarder(lookup),
    )
    assert (await hook.evaluate("s-1", shell_call("call-1"))).decision is PermissionDecision.ALLOW
    assert lookup.lookups == []


@pytest.mark.asyncio
async def test_worker_forwards_desktop_approval_by_default(tmp_path: Path) -> None:
    worker = DigitalWorker(
        base_url="https://example.test",
        auth=WorkerAuth.api_key("secret"),
        workspace=tmp_path,
        identity=WorkerIdentity("worker-1", "Worker"),
        identity_validator=IdentityValidator(),
        task_reporter=Reporter(),
    )
    # 平台能力来自 /api/v1/config，这里直接给出平台支持挂起
    forwarder_instance = worker._approval_hook._approval_forwarder
    assert forwarder_instance is not None
    forwarder_instance._support_suspend = AsyncMock(return_value=True)
    agent = worker._new_agent("flow-1")
    executed = 0

    async def write_file(_context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        nonlocal executed
        executed += 1
        return ToolResult(tool_call_id=call.id, success=True, result="written")

    agent.register_tool("write_file", write_file)
    try:
        result = await asyncio.wait_for(
            agent.tools.dispatch(
                ToolExecutionContext(session_id="s-1"),
                ToolCall(id="tc-1", name="write_file", run_id="run-1"),
            ),
            timeout=5,
        )
        assert result.is_suspend
        assert executed == 0
    finally:
        await agent.aclose()
