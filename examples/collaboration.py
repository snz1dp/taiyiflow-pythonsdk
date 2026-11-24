"""底层协同连接：接收平台任务并手动回报状态与结果。

需要任务状态机、重连对账与工具执行时，使用 DigitalWorker（见 worker_with_tasks.py）。
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys

from taiyiagent import CollaborationPlugin
from taiyiagent.collaboration import TaskCancel, TaskDispatch
from taiyiagent.errors import redact


async def main() -> None:
    stop = asyncio.Event()
    if sys.platform != "win32":
        loop = asyncio.get_running_loop()
        for signum in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(signum, stop.set)

    collaboration = CollaborationPlugin(
        base_url=os.environ["TAIYIFLOW_BASE_URL"],
        api_key=os.environ["TAIYIFLOW_API_KEY"],
        client_id=os.environ["TAIYIFLOW_CLIENT_ID"],
    )

    async def handle(task: TaskDispatch) -> None:
        await collaboration.send_task_status(task.task_id, "running")
        await collaboration.send_task_result(
            task.task_id, {"task_id": task.task_id, "input_value": task.input_value}
        )

    async def on_cancel(task: TaskCancel) -> None:
        print(f"任务 {task.task_id} 已被取消")

    async def on_kicked(reason: str) -> None:
        print(f"被平台踢下线：{reason}")
        stop.set()

    async def on_connection_error(error: Exception) -> None:
        print(f"协同连接被拒绝：{redact(error)}")

    (
        collaboration.on_task(handle)
        .on_task_cancel(on_cancel)
        .on_kicked(on_kicked)
        .on_connection_error(on_connection_error)
    )
    await collaboration.start()
    print("协同连接已建立，等待平台任务；Ctrl+C 退出")
    try:
        await stop.wait()
    finally:
        await collaboration.aclose()


if __name__ == "__main__":
    asyncio.run(main())
