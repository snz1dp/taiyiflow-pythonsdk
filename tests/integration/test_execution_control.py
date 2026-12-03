"""联调 #4：pause / attach / resume / retry / repeat（计划 7.2）。

前置条件：TAIYIFLOW_BASE_URL、TAIYIFLOW_API_KEY、TAIYIFLOW_FLOW_ID；后端支持执行控制与
可恢复检查点；Flow 对 LONG_PROMPT 输出较长的分步回答（平台在 pause 生效前答完时用例会明确失败）。
预期：attach 与 resume 沿用原 run_id，不重复执行工具；retry 与 repeat 才创建新 run；
同一检查点不能被并行恢复两次。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from taiyiagent import (
    AgentSession,
    ResumableCheckpoint,
    SessionConflictError,
    SessionState,
    StreamEvent,
    TaiyiAgent,
)
from tests.integration.conftest import IntegrationSettings
from tests.integration.support import (
    ExecutionRecorder,
    build_agent,
    consume,
    error_events,
)

pytestmark = pytest.mark.integration

LONG_PROMPT = (
    "请撰写一篇不少于 6000 字的超长技术综述，主题是分布式系统中的幂等设计。"
    "要求分二十个章节逐一展开，每章单独编号并包含原理阐述、正反案例、实现细节与常见误区，"
    "每章不少于 300 字。必须一次性完整输出全部二十章，中途不要总结、不要省略、不要使用任何工具。"
)
PAUSE_TOO_LATE = "平台在 pause 生效前已结束回答，未能进入 PAUSED；请换输出更长的 Flow 或提示词"
NO_CHECKPOINT = "平台未返回当前 run 的可恢复检查点"
FINISHED_STATES = {SessionState.DONE, SessionState.IDLE}


async def _paused_session(agent: TaiyiAgent, budget: float) -> AgentSession:
    """开始一轮对话并在首段文本后暂停，返回处于 PAUSED 的会话。"""
    session = agent.session()
    attempted = False

    async def on_event(event: StreamEvent) -> None:
        nonlocal attempted
        if attempted or event.message_text is None:
            return
        attempted = True
        try:
            await session.pause()
        except SessionConflictError:
            pass

    await consume(session.chat(LONG_PROMPT), budget, on_event)
    if session.state is not SessionState.PAUSED:
        pytest.fail(PAUSE_TOO_LATE)
    return session


def _run_id(session: AgentSession) -> str:
    run_id = session.run_context.run_id
    if not run_id:
        pytest.fail("SDK 未记录到服务端 run_id，无法核对是否沿用了原 run")
    return run_id


async def _checkpoint_for(agent: TaiyiAgent, session: AgentSession) -> ResumableCheckpoint:
    checkpoints = await agent.execution.list_resumable(agent.flow_id, session.session_id)
    checkpoint = next(
        (item for item in checkpoints if item.run_id == session.run_context.run_id), None
    )
    if checkpoint is None:
        pytest.fail(NO_CHECKPOINT)
    return checkpoint


async def test_resume_keeps_run_and_restart_creates_new_runs(
    settings: IntegrationSettings, workspace: Path, time_budget: float
) -> None:
    recorder = ExecutionRecorder()
    async with build_agent(settings, workspace, tool_hooks=[recorder]) as agent:
        session = await _paused_session(agent, time_budget)
        paused_run = _run_id(session)

        resumed = await consume(
            await session.resume(await _checkpoint_for(agent, session)), time_budget
        )
        assert not error_events(resumed)
        assert session.run_context.run_id == paused_run, "resume 不得创建新 run"
        assert session.state in FINISHED_STATES
        assert not recorder.duplicated(), "resume 后出现重复执行的工具调用"

        await consume(await session.retry(), time_budget)
        retried_run = _run_id(session)
        assert retried_run != paused_run, "retry 应创建新 run"

        await consume(await session.repeat(), time_budget)
        assert _run_id(session) not in {paused_run, retried_run}, "repeat 应创建新 run"
        assert not recorder.duplicated()


async def test_attach_replays_without_new_execution(
    settings: IntegrationSettings, workspace: Path, time_budget: float
) -> None:
    recorder = ExecutionRecorder()
    async with build_agent(settings, workspace, tool_hooks=[recorder]) as agent:
        session = await _paused_session(agent, time_budget)
        paused_run = _run_id(session)

        before = list(recorder.executed)
        attached = await consume(await session.attach(), time_budget)
        assert not error_events(attached)
        assert session.run_context.run_id == paused_run, "attach 不得创建新 run"
        assert recorder.executed == before, "attach 回放不得再次执行工具"


async def test_checkpoint_is_not_resumed_twice_in_parallel(
    settings: IntegrationSettings, workspace: Path, time_budget: float
) -> None:
    async with build_agent(settings, workspace) as agent:
        session = await _paused_session(agent, time_budget)
        checkpoint = await _checkpoint_for(agent, session)

        first = asyncio.create_task(consume(await session.resume(checkpoint), time_budget))
        await asyncio.sleep(0)
        with pytest.raises(SessionConflictError):
            await session.resume(checkpoint)
        await first
