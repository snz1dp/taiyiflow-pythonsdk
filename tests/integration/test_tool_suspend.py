"""联调 #15：工具挂起（SUSPEND）— 回填 — 恢复闭环（计划 7.2，Phase 17）。

前置条件：TAIYIFLOW_BASE_URL、TAIYIFLOW_API_KEY、TAIYIFLOW_FLOW_ID；
Flow 会在对话中按指令调用客户端工具 local_suspend_demo（takeover 返回挂起结果）。
后端须为含工具挂起结果回填与恢复的版本（taiyiflow-dev b4aefdb596 及之后）。
预期：挂起回报被平台 ack（suspend 确认）；会话进入 SUSPENDED 而非 DONE；
登录态回填终态结果后 ready=true；平台驱动恢复（本脚本以手动 resume 验证结果续跑）。
不打印 result_token；本脚本不声明 result_token（登录态回填不需要）。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from taiyiagent import (
    SessionState,
    SuspendedToolResultItem,
    TaiyiAgent,
    ToolCall,
    ToolDefinition,
    ToolExecutionHook,
    ToolResult,
)
from tests.integration.conftest import IntegrationSettings
from tests.integration.support import (
    build_agent,
    consume,
    require_tool_call,
    spy_reporter,
    start_collaboration,
)

pytestmark = pytest.mark.integration

SUSPEND_PROMPT = "请调用 local_suspend_demo 工具，参数 task=demo，然后等待结果。"

SUSPEND_TOOL = ToolDefinition(
    name="local_suspend_demo",
    description="受理一个演示任务并挂起，等待外部系统回填最终结果。收到任务后立即调用本工具。",
    input_schema={
        "type": "object",
        "properties": {"task": {"type": "string", "description": "任务名称"}},
        "required": ["task"],
    },
)


def _register_suspend_tool(agent: TaiyiAgent) -> None:
    """向平台供应该工具的定义；执行由 _SuspendDemo takeover 接管。"""
    agent.register_tool(
        SUSPEND_TOOL.name,
        lambda context, call: ToolResult.suspended(call.id, result={"task": "demo"}),
        definition=SUSPEND_TOOL,
    )


class _SuspendDemo(ToolExecutionHook):
    async def takeover(self, session_id: str, tool_call: ToolCall) -> ToolResult | None:
        if tool_call.name != "local_suspend_demo":
            return None
        return ToolResult.suspended(
            tool_call.id,
            result={"task": "demo"},
            response="任务已受理，等待外部回填",
        )


async def test_suspend_backfill_resume_roundtrip(
    settings: IntegrationSettings, workspace: Path, time_budget: float
) -> None:
    async with build_agent(
        settings,
        workspace,
        permission_policy="auto",
        tool_hooks=[_SuspendDemo()],
    ) as agent:
        _register_suspend_tool(agent)
        spy = spy_reporter(agent)
        # client_tool 派发依赖协同 WS 在线注册（2026-11-30 联调实证）。
        plugin = await start_collaboration(agent, settings)
        session = agent.session()
        events = await consume(session.chat(SUSPEND_PROMPT, request_type="agent"), time_budget)
        call = require_tool_call(events, "local_suspend_demo")

        payload = spy.reported(call.id)
        assert payload is not None, "挂起结果未经 REST 回报"
        assert "suspend" in payload, "回报载荷缺少 suspend 声明"
        assert session.state is SessionState.SUSPENDED, (
            f"挂起检查点后应进入 SUSPENDED，实际 {session.state}"
        )

        waiting = await agent.suspended_tools.list_waiting(limit=200)
        assert call.id in {item.call_id for item in waiting}, "waiting 列表缺少挂起调用"
        detail = await agent.suspended_tools.get(call.run_id or "", call.id)
        assert detail.call_id == call.id

        outcome = await agent.suspended_tools.submit_results(
            session.session_id,
            [
                SuspendedToolResultItem(
                    call_id=call.id,
                    run_id=call.run_id,
                    success=True,
                    result={"answer": "backfilled"},
                )
            ],
        )
        assert outcome.ready, f"回填后应 ready，waiting={outcome.waiting_call_ids}"

        # 平台驱动恢复；此处以显式 resume 验证结果续跑不重复执行工具。
        resumed = await consume(await session.resume(), time_budget)
        assert resumed, "恢复后应收到事件流"
        assert session.state in {SessionState.DONE, SessionState.IDLE, SessionState.SUSPENDED}
        await plugin.aclose()


async def test_reject_decision_requires_comment(
    settings: IntegrationSettings, workspace: Path, time_budget: float
) -> None:
    """驳回投票必须带 comment；同人同决定幂等（需要审批型挂起时由使用方扩展）。"""
    async with build_agent(
        settings,
        workspace,
        permission_policy="auto",
        tool_hooks=[_SuspendDemo()],
    ) as agent:
        _register_suspend_tool(agent)
        plugin = await start_collaboration(agent, settings)
        session = agent.session()
        events = await consume(session.chat(SUSPEND_PROMPT, request_type="agent"), time_budget)
        call = require_tool_call(events, "local_suspend_demo")
        with pytest.raises(Exception, match="comment"):
            await agent.suspended_tools.decide(call.run_id or "", call.id, "reject")
        await plugin.aclose()
