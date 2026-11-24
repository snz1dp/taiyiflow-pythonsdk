"""断线后的对账与恢复：MANUAL 下核对平台状态再 attach，AUTO 下由 SDK 完成对账。"""

from __future__ import annotations

import asyncio
import os

from taiyiagent import (
    AgentSession,
    SessionState,
    SessionStream,
    TaiyiAgent,
    TransportError,
)
from taiyiagent.errors import redact

PROMPT = "请分步骤说明如何设计一个幂等的支付回调接口"
ACTIVE_RUN_STATUSES = frozenset({"running", "resuming", "network_freezing", "pause_requested"})


async def consume(stream: SessionStream) -> None:
    async for event in stream:
        if event.message_text is not None:
            print(event.message_text, end="", flush=True)
    print()


async def manual_reconcile(agent: TaiyiAgent, session: AgentSession) -> None:
    """只在平台确认原 run 仍在执行时 attach；其余情况如实报告，不新建执行。"""
    flow_id = await agent.resolve_flow_id()
    status = await agent.session_api.get(flow_id, session.session_id)
    if not isinstance(status, dict):
        raise RuntimeError("Session status response must be an object")
    run_status = status.get("run_status")
    still_running = status.get("executing_run_id") == session.run_context.run_id and (
        status.get("executing") is True or run_status in ACTIVE_RUN_STATUSES
    )
    if still_running:
        print("平台确认原 run 仍在执行，重新接入")
        await consume(await session.attach())
        return
    checkpoints = await agent.execution.list_resumable(flow_id, session.session_id)
    print(f"平台 run_status={run_status or '未知'}，可恢复 checkpoint {len(checkpoints)} 个")
    print("有 checkpoint 时按 execution_control.py 的方式 resume，否则交由人工处理")


async def main() -> None:
    policy = os.environ.get("TAIYIFLOW_RECOVERY_POLICY", "manual")
    if policy not in {"manual", "auto"}:
        raise SystemExit("TAIYIFLOW_RECOVERY_POLICY 只能是 manual 或 auto")

    async with TaiyiAgent(
        base_url=os.environ["TAIYIFLOW_BASE_URL"],
        api_key=os.environ["TAIYIFLOW_API_KEY"],
        flow_id=os.environ["TAIYIFLOW_FLOW_ID"],
        recovery_policy=policy,
    ) as agent:
        session = agent.session()
        try:
            await consume(session.chat(PROMPT))
        except TransportError as error:
            if policy == "manual" and session.state is SessionState.ERROR:
                print(f"连接中断：{redact(error)}")
                await manual_reconcile(agent, session)
                return
            raise

        if session.state is SessionState.DISCONNECTED:
            print("连接在服务端 close 事件之前中断")
            await manual_reconcile(agent, session)
        elif policy == "auto":
            recovered = session.run_context.recovery_generation > 1
            print("SDK 已对账并完成恢复" if recovered else "本次未发生恢复")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except TransportError as error:
        raise SystemExit(f"无法恢复：{redact(error)}") from error
