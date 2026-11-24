"""联调 #3：工具接管、写操作审批、拒绝和超时（计划 7.2）。

前置条件：TAIYIFLOW_BASE_URL、TAIYIFLOW_API_KEY、TAIYIFLOW_FLOW_ID；
Flow 会在对话中按指令调用客户端工具（内置工具已启用，write_file 等写工具进入审批）。
预期：结果经 REST 回报；拒绝或超时形成失败结果并同样回报。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from taiyiagent import (
    SessionState,
    StreamEvent,
    TaiyiAgent,
    ToolCall,
    ToolExecutionHook,
    ToolResult,
)
from tests.integration.conftest import IntegrationSettings
from tests.integration.support import (
    ExecutionRecorder,
    build_agent,
    consume,
    only_reported_call,
    require_tool_call,
    settle_approval,
    spy_reporter,
    text_of,
    tool_calls,
)

pytestmark = pytest.mark.integration

TAKEOVER_PROMPT = "请调用 local_echo 工具，参数 message=hello，然后告诉我它返回的内容。"
WRITE_PROMPT = "请在工作区新建文件 approval-note.txt，内容写 ok，完成后告诉我。"
WRITE_TOOLS = ("write_file", "file_edit", "shell")
NO_WRITE_CALL = "平台未下发写工具调用；请确认 Flow 已启用内置工具且能按指令触发 write_file"


class _LocalEcho(ToolExecutionHook):
    async def takeover(self, session_id: str, tool_call: ToolCall) -> ToolResult | None:
        if tool_call.name != "local_echo":
            return None
        return ToolResult.ok(tool_call.id, {"echo": tool_call.arguments_dict})


async def test_hook_takeover_result_is_reported(
    settings: IntegrationSettings, workspace: Path, time_budget: float
) -> None:
    recorder = ExecutionRecorder()
    async with build_agent(
        settings,
        workspace,
        permission_policy="auto",
        tool_hooks=[recorder, _LocalEcho()],
    ) as agent:
        spy = spy_reporter(agent)
        session = agent.session()
        events = await consume(session.chat(TAKEOVER_PROMPT), time_budget)
        call = require_tool_call(events, "local_echo")
        await _assert_platform_recorded(agent, session.session_id, call)

    result = recorder.results[call.id]
    assert result.success
    assert result.result == {"echo": {"message": "hello"}}
    payload = spy.reported(call.id)
    assert payload is not None, "takeover result was not reported to the platform"
    assert payload["success"] is True
    assert recorder.executed.count(call.id) == 1
    assert text_of(events).strip()


async def test_write_tool_runs_only_after_approval(
    settings: IntegrationSettings, workspace: Path, time_budget: float
) -> None:
    recorder = ExecutionRecorder()
    async with build_agent(settings, workspace, tool_hooks=[recorder]) as agent:
        spy = spy_reporter(agent)
        session = agent.session()

        async def approve(event: StreamEvent) -> None:
            for call in tool_calls([event], *WRITE_TOOLS):
                await settle_approval(session, call.id, session.approve, time_budget)

        await consume(session.chat(WRITE_PROMPT), time_budget, approve)
        call_id = only_reported_call(spy, NO_WRITE_CALL)

    assert recorder.executed == [call_id], "写工具不得在批准前执行"
    assert recorder.results[call_id].success
    assert spy.reported(call_id) is not None and spy.reported(call_id)["success"] is True


async def test_denied_write_reports_failure(
    settings: IntegrationSettings, workspace: Path, time_budget: float
) -> None:
    recorder = ExecutionRecorder()
    async with build_agent(settings, workspace, tool_hooks=[recorder]) as agent:
        spy = spy_reporter(agent)
        session = agent.session()

        async def deny(event: StreamEvent) -> None:
            for call in tool_calls([event], *WRITE_TOOLS):
                await settle_approval(
                    session,
                    call.id,
                    lambda call_id: session.deny(call_id, "operator denied"),
                    time_budget,
                )

        await consume(session.chat(WRITE_PROMPT), time_budget, deny)
        call_id = only_reported_call(spy, NO_WRITE_CALL)

    assert call_id not in recorder.executed
    payload = spy.reported(call_id)
    assert payload is not None and payload["success"] is False
    assert "operator denied" in (payload["error_message"] or "")


async def test_unanswered_approval_times_out_as_failure(
    settings: IntegrationSettings, workspace: Path, time_budget: float
) -> None:
    async with build_agent(settings, workspace, permission_timeout=2) as agent:
        spy = spy_reporter(agent)
        session = agent.session()
        await consume(session.chat(WRITE_PROMPT), time_budget)
        call_id = only_reported_call(spy, NO_WRITE_CALL)

    payload = spy.reported(call_id)
    assert payload is not None and payload["success"] is False
    assert "超时" in (payload["error_message"] or "")
    assert session.state in {SessionState.DONE, SessionState.IDLE}


async def _assert_platform_recorded(agent: TaiyiAgent, session_id: str, call: ToolCall) -> None:
    if not call.message_id:
        return
    records = await agent.tool_call_records.by_call_id(
        agent.flow_id or await agent.resolve_flow_id(),
        session_id,
        call.message_id,
        call.run_id,
    )
    assert call.id in records, "平台工具调用记录中找不到已回报的 call_id"
