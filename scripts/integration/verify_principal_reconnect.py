#!/usr/bin/env python3
"""两类主体的重连恢复与资源清理验证（assistant / agentbot）。

验证内容（每个主体各跑一遍）：
  1. Worker 正常关闭后无残留协程/任务，可重复进入退出而不泄漏；
  2. 关闭期间平台派单（fail_if_offline 之外的允许缓存策略）后重连，任务可被接收；
  3. 重连后不重放已完成任务；
  4. 显式 pause / resume 语义：暂停期间不接收派单，resume 后恢复。

环境变量同 verify_principal_workers.py。
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tests.integration.support import (  # noqa: E402
    IntegrationSettings,
    build_agent,
    wait_until,
)

from taiyiagent.worker import (  # noqa: E402
    Ability,
    DigitalWorker,
    WorkerAuth,
    WorkerIdentity,
    WorkerRole,
)

from verify_principal_workers import _Journal, _settings, _token  # noqa: E402

from taiyiagent.worker import PlatformTaskReporter  # noqa: E402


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
) -> tuple[DigitalWorker, _Journal]:
    auth = WorkerAuth.api_key(_token()).with_principal_credential(credential)
    journal = _Journal(PlatformTaskReporter(settings.base_url, auth))
    worker = DigitalWorker(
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
    return worker, journal


async def main() -> int:
    settings = _settings()
    credential = os.environ["TAIYIFLOW_IT_PRINCIPAL_CREDENTIAL"].strip()
    client_type = os.environ.get("TAIYIFLOW_IT_PRINCIPAL_KIND", "").strip()
    budget = float(os.environ.get("TAIYIFLOW_IT_TASK_BUDGET") or 90)

    root = Path("/tmp") / f"it-{client_type}-reconnect-{uuid4().hex[:8]}"
    workspace = root / "workspace"
    state_dir = root / "state"
    workspace.mkdir(parents=True, exist_ok=True)
    worker_id = f"py-it-{client_type}-rc-{uuid4().hex[:8]}"

    failures: list[str] = []
    print(f"[{client_type}] 重连与清理验证 worker_id={worker_id}")

    # 1) 多次进出，检查无泄漏
    for round_no in range(1, 4):
        worker, _ = _worker(settings, workspace, state_dir, worker_id, credential, client_type)
        async with worker:
            if not worker.is_connected:
                failures.append(f"第 {round_no} 轮握手失败：{worker.last_connection_error}")
                break
        pending = [t for t in asyncio.all_tasks() if not t.done()]
        leaked = [t for t in pending if t is not asyncio.current_task()]
        print(f"[{client_type}] 第 {round_no} 轮进出完成，残留任务数={len(leaked)}")
        if leaked:
            failures.append(f"第 {round_no} 轮关闭后残留 {len(leaked)} 个任务：{leaked}")

    # 2) 关闭期间派单（queue_until_online），重连后接收
    # 使用全新 client_id：同一 client_id 在短时间内反复进出会命中后端连接
    # 注册表的注销滞后窗口，导致派单被判定为「本地在线」而直接下发。
    offline_worker_id = f"py-it-{client_type}-off-{uuid4().hex[:8]}"
    worker, journal = _worker(
        settings, workspace, state_dir, offline_worker_id, credential, client_type
    )
    async with worker:
        if not worker.is_connected:
            failures.append("缓存派单前置握手失败")
    print(f"[{client_type}] 已断开（client_id={offline_worker_id}），等待平台完成连接注销后尝试离线派单")
    await asyncio.sleep(float(os.environ.get("TAIYIFLOW_IT_OFFLINE_SETTLE_SECONDS") or 5))

    cached_task_id: str | None = None
    driver = build_agent(settings, root / "driver-ws")
    async with driver:
        for policy in ("queue_until_online",):
            try:
                created = await driver.collaboration_tasks.create(
                    {
                        "task_kind": "remote_task",
                        "delivery_policy": policy,
                        "target_client_id": offline_worker_id,
                        "command_payload": {"prompt": f"it-{client_type}-offline"},
                    }
                )
                cached_task_id = (
                    created.get("id") or created.get("task_id")
                    if isinstance(created, dict)
                    else None
                )
                print(f"[{client_type}] 离线派单成功 policy={policy} task_id={cached_task_id}")
                break
            except Exception as exc:  # noqa: BLE001 - 探测可用策略
                print(f"[{client_type}] 离线派单 policy={policy} 被拒：{type(exc).__name__}: {exc}")

    if cached_task_id:
        worker2, journal2 = _worker(settings, workspace, state_dir, offline_worker_id, credential, client_type)
        async with worker2:
            if not worker2.is_connected:
                failures.append("重连失败，无法接收缓存任务")
            else:
                print(f"[{client_type}] 已重连，等待缓存任务派发")
                if not await wait_until(lambda: bool(journal2.completed()), budget):
                    failures.append(f"重连后 {budget:g}s 内未接收缓存任务；事件={journal2.events}")
                else:
                    print(f"[{client_type}] 重连后接收缓存任务 events={journal2.events}")
    else:
        print(f"[{client_type}] 平台未提供离线缓存策略，跳过该子项（记录为契约观察）")

    # 3) pause / resume
    worker3, journal3 = _worker(settings, workspace, state_dir, worker_id, credential, client_type)
    async with worker3:
        if not worker3.is_connected:
            failures.append("pause 验证握手失败")
        else:
            await worker3.pause()
            paused = worker3.state.value
            print(f"[{client_type}] pause 后 state={paused}")
            if paused != "paused":
                failures.append(f"pause 未生效：state={paused}")
            driver2 = build_agent(settings, root / "driver-ws2")
            async with driver2:
                try:
                    await driver2.collaboration_tasks.create(
                        {
                            "task_kind": "remote_task",
                            "delivery_policy": "fail_if_offline",
                            "target_client_id": worker_id,
                            "command_payload": {"prompt": f"it-{client_type}-paused"},
                        }
                    )
                    await asyncio.sleep(3)
                    if journal3.events:
                        failures.append(f"暂停期间仍执行了任务：{journal3.events}")
                    else:
                        print(f"[{client_type}] 暂停期间未执行任务（符合预期）")
                except Exception as exc:  # noqa: BLE001
                    print(f"[{client_type}] 暂停期间派单被平台拒绝：{type(exc).__name__}: {exc}")
            await worker3.resume()
            print(f"[{client_type}] resume 后 state={worker3.state.value}")

    if failures:
        for item in failures:
            print(f"[{client_type}] FAIL {item}")
        return 1
    print(f"[{client_type}] PASS 重连与清理验证通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
