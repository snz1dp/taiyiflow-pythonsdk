"""自定义 task handler：接管该 Worker 收到的全部任务，返回值作为任务结果回报平台。"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from pathlib import Path

from taiyiagent.collaboration import TaskDispatch
from taiyiagent.transport import JsonValue
from taiyiagent.worker import (
    Ability,
    DigitalWorker,
    WorkerAuth,
    WorkerIdentity,
    WorkerRole,
)


class EchoHandler:
    async def execute(
        self, task: TaskDispatch, progress: Callable[[JsonValue], Awaitable[None]]
    ) -> JsonValue:
        await progress({"stage": "received"})
        return {"task_id": task.task_id, "input_value": task.input_value, "handled": True}


class ConfiguredIdentityOnly:
    """身份治理由使用方负责：这里只接受与环境变量一致的 workerId。"""

    def __init__(self, worker_id: str) -> None:
        self._worker_id = worker_id

    def validate(
        self, identity: WorkerIdentity, role: WorkerRole, abilities: frozenset[Ability]
    ) -> None:
        if identity.worker_id != self._worker_id:
            raise ValueError("Worker identity does not match TAIYIFLOW_WORKER_ID")


async def main() -> None:
    worker_id = os.environ["TAIYIFLOW_WORKER_ID"]
    worker = DigitalWorker(
        base_url=os.environ["TAIYIFLOW_BASE_URL"],
        auth=WorkerAuth.api_key(os.environ["TAIYIFLOW_API_KEY"]),
        workspace=Path(os.environ.get("TAIYIFLOW_WORKSPACE", "./workspace")),
        identity=WorkerIdentity(worker_id, "taiyiflow-echo-worker"),
        abilities=frozenset({Ability.files()}),
        identity_validator=ConfiguredIdentityOnly(worker_id),
        state_dir=os.environ.get("TAIYIFLOW_WORKER_STATE_DIR"),
        task_handler=EchoHandler(),
    )
    async with worker:
        print(f"Worker {worker_id} 已连接，等待平台任务；Ctrl+C 退出")
        await worker.wait()


if __name__ == "__main__":
    asyncio.run(main())
