#!/usr/bin/env python3
"""验证 queue_until_online 任务在重连后是否被 WS 补投执行。

流程：
  1. 以 client_id=X 握手后立即关闭（确认任务进入 pending 排队）；
  2. 用同一 client_id=X 重新握手，观察是否收到 task.dispatch；
  3. 若 90 秒内未收到，打印平台任务状态用于定位（pending 说明补投未触发）。
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tests.integration.support import build_agent  # noqa: E402

from verify_principal_workers import _settings  # noqa: E402
from verify_principal_reconnect import _worker  # noqa: E402


async def main() -> int:
    settings = _settings()
    credential = os.environ["TAIYIFLOW_IT_PRINCIPAL_CREDENTIAL"].strip()
    client_type = os.environ.get("TAIYIFLOW_IT_PRINCIPAL_KIND", "").strip()
    budget = float(os.environ.get("TAIYIFLOW_IT_TASK_BUDGET") or 90)

    root = Path("/tmp") / f"it-{client_type}-backfill-{uuid4().hex[:8]}"
    workspace = root / "workspace"
    state_dir = root / "state"
    workspace.mkdir(parents=True, exist_ok=True)
    worker_id = f"py-it-{client_type}-bf-{uuid4().hex[:8]}"
    print(f"[{client_type}] 补投验证 client_id={worker_id}")

    worker, _journal = _worker(settings, workspace, state_dir, worker_id, credential, client_type)
    async with worker:
        if not worker.is_connected:
            print(f"[{client_type}] 首次握手失败：{worker.last_connection_error}")
            return 1
    await asyncio.sleep(3)

    driver = build_agent(settings, root / "driver-ws")
    async with driver:
        created = await driver.collaboration_tasks.create(
            {
                "task_kind": "remote_task",
                "delivery_policy": "queue_until_online",
                "target_client_id": worker_id,
                "command_payload": {"prompt": f"it-{client_type}-backfill"},
            }
        )
        task_id = created.get("id") if isinstance(created, dict) else None
        record = await driver.collaboration_tasks.get(task_id)
        print(
            f"[{client_type}] 派单后 status={record.get('status')} "
            f"channel={(record.get('status_payload') or {}).get('delivery_channel')}"
        )

        worker2, journal2 = _worker(settings, workspace, state_dir, worker_id, credential, client_type)
        async with worker2:
            if not worker2.is_connected:
                print(f"[{client_type}] 重连失败：{worker2.last_connection_error}")
                return 1
            print(f"[{client_type}] 已重连，等待 WS 补投")
            deadline = asyncio.get_running_loop().time() + budget
            while asyncio.get_running_loop().time() < deadline:
                if journal2.completed():
                    break
                await asyncio.sleep(0.5)
            print(f"[{client_type}] 收到事件={journal2.events}")

        after = await driver.collaboration_tasks.get(task_id)
        print(
            f"[{client_type}] 结束时 status={after.get('status')} "
            f"version={after.get('version')} "
            f"payload={(after.get('status_payload') or {})}"
        )
    ok = bool(journal2.events)
    print(f"[{client_type}] {'PASS 补投成功' if ok else 'FAIL 未收到补投任务'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
