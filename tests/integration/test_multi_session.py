"""联调 #2：多会话并行和单会话取消（计划 7.2）。

前置条件：TAIYIFLOW_BASE_URL、TAIYIFLOW_API_KEY、TAIYIFLOW_FLOW_ID；
服务端会话并发配额至少为 2；Flow 能按指令回复固定单词。
预期：事件不串流；取消一个会话不影响其他会话。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from taiyiagent import AgentSession, SessionState, StreamEvent
from tests.integration.conftest import IntegrationSettings
from tests.integration.support import build_agent, consume, text_of

pytestmark = pytest.mark.integration

LONG_PROMPT = "请写一篇 3000 字的长文介绍 Python 的历史，不要提前结束。"


async def test_parallel_sessions_do_not_cross_streams(
    settings: IntegrationSettings, workspace: Path, time_budget: float
) -> None:
    async with build_agent(settings, workspace) as agent:
        first = agent.session()
        second = agent.session()
        first_events, second_events = await asyncio.gather(
            consume(first.chat("只回复单词 ALPHA，不要输出任何其他内容。"), time_budget),
            consume(second.chat("只回复单词 BETA，不要输出任何其他内容。"), time_budget),
        )

    assert first.session_id != second.session_id
    first_text, second_text = text_of(first_events), text_of(second_events)
    assert "ALPHA" in first_text and "BETA" not in first_text
    assert "BETA" in second_text and "ALPHA" not in second_text
    assert first.state is SessionState.DONE
    assert second.state is SessionState.DONE


async def test_cancelling_one_session_leaves_the_other_running(
    settings: IntegrationSettings, workspace: Path, time_budget: float
) -> None:
    async with build_agent(settings, workspace) as agent:
        cancelled = agent.session()
        survivor = agent.session()
        cancel_once = _CancelAfterFirstText(cancelled)
        cancelled_events, survivor_events = await asyncio.gather(
            consume(cancelled.chat(LONG_PROMPT), time_budget, cancel_once),
            consume(survivor.chat("只回复单词 GAMMA，不要输出任何其他内容。"), time_budget),
        )

    assert cancel_once.triggered, "no text arrived before cancel"
    assert cancelled.state is SessionState.CANCELLED
    assert survivor.state is SessionState.DONE
    assert "GAMMA" in text_of(survivor_events)
    assert not [event for event in cancelled_events if event.is_error]


class _CancelAfterFirstText:
    def __init__(self, session: AgentSession) -> None:
        self._session = session
        self.triggered = False

    async def __call__(self, event: StreamEvent) -> None:
        if self.triggered or event.message_text is None:
            return
        self.triggered = True
        await self._session.cancel()
