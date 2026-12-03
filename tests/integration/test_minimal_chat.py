"""联调 #1：最小 WS 对话与 SSE 强制模式（计划 7.2）。

前置条件：TAIYIFLOW_BASE_URL、TAIYIFLOW_API_KEY、TAIYIFLOW_FLOW_ID；Flow 可正常对话。
预期：两种协议均收到文本与 close，会话 DONE，无意外重试。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from taiyiagent import SessionState
from tests.integration.conftest import IntegrationSettings
from tests.integration.support import build_agent, consume, text_of

pytestmark = pytest.mark.integration

PROMPT = "你好，请用一句话介绍你自己。"


@pytest.mark.parametrize("protocol", ["websocket", "sse"])
async def test_chat_over_each_protocol(
    settings: IntegrationSettings,
    workspace: Path,
    time_budget: float,
    protocol: str,
) -> None:
    async with build_agent(settings, workspace, stream_protocol=protocol) as agent:
        session = agent.session()
        events = await consume(session.chat(PROMPT), time_budget)

    assert text_of(events).strip(), "no message text received"
    assert any(event.is_close for event in events), "no close event received"
    assert not [event for event in events if event.is_error], "unexpected error event"
    assert session.state is SessionState.DONE
    # recovery_generation 是流启动代际计数（Java startExecution 同源）：
    # 正常一次 start 后为 1；>1 才意味着发生了恢复/重启。
    assert session.run_context.recovery_generation == 1, "unexpected recovery attempt"
