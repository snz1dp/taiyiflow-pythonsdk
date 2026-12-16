#!/usr/bin/env python3
"""定位「离线派单被判定为本地投递」的根因（僵尸连接 vs 排队补投）。

对照实验（同一 client_id 连续三次断开后立即派单）：
  A. 断开后立即派单（0 秒静默）
  B. 断开后静默 8 秒再派单
  C. 断开后静默 30 秒再派单

每次派单后读取任务记录，打印 status / status_payload.delivery_channel：
  - delivery_channel=client_websocket 且 status=dispatched 表示后端命中了本地连接索引；
  - status=pending 且 delivery_state=queued 表示正确进入排队，可被重连补投。

只读诊断脚本，不修改平台状态。
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tests.integration.support import IntegrationSettings, build_agent  # noqa: E402

from taiyiagent.worker import (  # noqa: E402
    Ability,
    DigitalWorker,
    PlatformTaskReporter,
    WorkerAuth,
    WorkerIdentity,
    WorkerRole,
)

from verify_principal_workers import _Journal, _settings, _token  # noqa: E402


class _AcceptIdentity:
    def validate(
        self, identity: WorkerIdentity, role: WorkerRole, abilities: frozenset[Ability]
    ) -> None:
        return None


def _worker(
    settings: IntegrationSettings,
    workspace: Path,
    state_dir: Path,
    worker_id: str,
    credential: str,
    client_type: str,
) -> DigitalWorker:
    auth = WorkerAuth.api_key(_token()).with_principal_credential(credential)
    journal = _Journal(PlatformTaskReporter(settings.base_url, auth))
    return DigitalWorker(
        base_url=settings.base_url,
        auth=auth,
        workspace=workspace,
        identity=WorkerIdentity(worker_id, f"taiyiflow-it-{client_type}"),
        client_id=worker_id,
        device_id=worker_id + "-dev",
        client_type="desktop",
        collaboration_client_type=client_type,
        abilities=frozenset({Ability.files()}),
        identity_validator=_AcceptIdentity(),
        state_dir=state_dir,
        task_handler=journal,
        task_reporter=journal,
        enable_builtin_tools=False,
    )


async def main() -> int:
    settings = _settings()
    credential = os.environ["TAIYIFLOW_IT_PRINCIPAL_CREDENTIAL"].strip()
    client_type = os.environ.get("TAIYIFLOW_IT_PRINCIPAL_KIND", "").strip()

    root = Path("/tmp") / f"it-{client_type}-diag-{uuid4().hex[:8]}"
    workspace = root / "workspace"
    state_dir = root / "state"
    workspace.mkdir(parents=True, exist_ok=True)
    worker_id = f"py-it-{client_type}-diag-{uuid4().hex[:8]}"

    driver = build_agent(settings, root / "driver-ws")
    print(f"[{client_type}] 诊断 client_id={worker_id}")

    async with driver:
        for settle in (0, 8, 30):
            worker = _worker(settings, workspace, state_dir, worker_id, credential, client_type)
            async with worker:
                if not worker.is_connected:
                    print(f"[{client_type}] 握手失败：{worker.last_connection_error}")
                    return 1
            if settle:
                await asyncio.sleep(settle)
            created = await driver.collaboration_tasks.create(
                {
                    "task_kind": "remote_task",
                    "delivery_policy": "queue_until_online",
                    "target_client_id": worker_id,
                    "command_payload": {"prompt": f"it-{client_type}-diag-{settle}"},
                }
            )
            task_id = created.get("id") if isinstance(created, dict) else None
            record = await driver.collaboration_tasks.get(task_id)
            channel = (record.get("status_payload") or {}).get("delivery_channel")
            print(
                f"[{client_type}] settle={settle}s task={task_id} "
                f"status={record.get('status')} channel={channel} "
                f"version={record.get('version')}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
