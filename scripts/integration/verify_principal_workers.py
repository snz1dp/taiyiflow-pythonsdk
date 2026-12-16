#!/usr/bin/env python3
"""两类接入主体的真实 Worker 全链路验证（assistant / agentbot）。

验证内容（每个主体各跑一遍）：
  1. Worker 以 tyac- 接入凭证握手，平台解析出的 principal 与预期一致；
  2. 由驱动 Agent 经 REST 向该 Worker 派发 remote_task（fail_if_offline）；
  3. Worker 先回报 running，再执行 handler，最后回报终态 success；
  4. 同一 state_dir 重启后不重放已完成任务。

凭证只经 X-Taiyi-Principal-Credential 头发送，不进入 URL、日志与输出。

环境变量：
  TAIYIFLOW_BASE_URL                 网关 composer 地址
  TAIYIFLOW_IT_TOKEN_FILE            SSO 会话令牌文件
  TAIYIFLOW_FLOW_ID                  派单与驱动用的 Flow
  TAIYIFLOW_IT_PRINCIPAL_CREDENTIAL  被测主体的 tyac- 凭证
  TAIYIFLOW_IT_PRINCIPAL_KIND           被测主体类型（assistant / agentbot）
  TAIYIFLOW_IT_EXPECTED_PRINCIPAL    预期 principal_id
  TAIYIFLOW_IT_RESTART_OBSERVE_SECONDS  重启观察秒数（默认 12）
"""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tests.integration.support import (  # noqa: E402
    IntegrationSettings,
    build_agent,
    wait_until,
)

from taiyiagent.collaboration import TaskDispatch  # noqa: E402
from taiyiagent.transport import JsonValue  # noqa: E402
from taiyiagent.worker import (  # noqa: E402
    Ability,
    DigitalWorker,
    PlatformTaskReporter,
    WorkerAuth,
    WorkerIdentity,
    WorkerRole,
)

TERMINAL = {"success", "failure", "cancelled"}


class _AcceptIdentity:
    def validate(
        self, identity: WorkerIdentity, role: WorkerRole, abilities: frozenset[Ability]
    ) -> None:
        return None


class _Journal:
    """自定义 handler 兼回报拦截：按序记录事件并照常向平台回报。"""

    def __init__(self, platform: PlatformTaskReporter) -> None:
        self._platform = platform
        self.events: list[tuple[str, str]] = []

    async def execute(
        self, task: TaskDispatch, progress: Callable[[JsonValue], Awaitable[None]]
    ) -> JsonValue:
        self.events.append(("execute", task.task_id))
        await progress({"stage": "it-handler"})
        return {"task_id": task.task_id, "handled": True, "client_type": os.environ.get(
            "TAIYIFLOW_IT_PRINCIPAL_KIND", ""
        )}

    async def running(self, task: TaskDispatch, progress: JsonValue = None) -> None:
        self.events.append(("running", task.task_id))
        await self._platform.running(task, progress)

    async def success(self, task: TaskDispatch, result: JsonValue) -> None:
        self.events.append(("success", task.task_id))
        await self._platform.success(task, result)

    async def failure(self, task: TaskDispatch, error: str) -> None:
        self.events.append(("failure", task.task_id))
        await self._platform.failure(task, error)

    async def cancelled(self, task: TaskDispatch, cancel_request_id: str) -> None:
        self.events.append(("cancelled", task.task_id))
        await self._platform.cancelled(task, cancel_request_id)

    async def aclose(self) -> None:
        await self._platform.aclose()

    def completed(self) -> set[str]:
        return {task_id for kind, task_id in self.events if kind in TERMINAL}


def _settings() -> IntegrationSettings:
    return IntegrationSettings(
        base_url=os.environ["TAIYIFLOW_BASE_URL"].strip(),
        api_key=os.environ.get("TAIYIFLOW_API_KEY", "").strip() or "it-placeholder",
        flow_id=os.environ["TAIYIFLOW_FLOW_ID"].strip(),
    )


def _token() -> str:
    path = os.environ.get("TAIYIFLOW_IT_TOKEN_FILE", "")
    if path:
        return Path(path).read_text(encoding="utf-8").strip()
    return os.environ.get("TAIYIFLOW_API_KEY", "").strip()


def _phase(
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
    expected_principal = os.environ.get("TAIYIFLOW_IT_EXPECTED_PRINCIPAL", "").strip()
    observe = float(os.environ.get("TAIYIFLOW_IT_RESTART_OBSERVE_SECONDS") or 12)
    budget = float(os.environ.get("TAIYIFLOW_IT_TASK_BUDGET") or 90)

    root = Path("/tmp") / f"it-{client_type}-{uuid4().hex[:8]}"
    workspace = root / "workspace"
    state_dir = root / "state"
    workspace.mkdir(parents=True, exist_ok=True)

    worker_id = f"py-it-{client_type}-{uuid4().hex[:8]}"
    failures: list[str] = []

    print(f"[{client_type}] worker_id={worker_id} expected_principal={expected_principal or '<unset>'}")

    worker, journal = _phase(settings, workspace, state_dir, worker_id, credential, client_type)
    async with worker:
        if not worker.is_connected:
            print(f"[{client_type}] FAIL 握手失败：{worker.last_connection_error}")
            return 1
        actual = worker.principal_id
        print(f"[{client_type}] 握手成功 principal={actual}")
        if expected_principal and actual != expected_principal:
            failures.append(f"principal 不一致：期望 {expected_principal}，实际 {actual}")

        driver = build_agent(settings, root / "driver-ws")
        async with driver:
            created = await driver.collaboration_tasks.create(
                {
                    "task_kind": "remote_task",
                    "delivery_policy": "fail_if_offline",
                    "target_client_id": worker_id,
                    "command_payload": {"prompt": f"it-{client_type}-roundtrip"},
                }
            )
        task_id = (created.get("id") or created.get("task_id")) if isinstance(created, dict) else None
        print(f"[{client_type}] 派单 task_id={task_id}")
        if not task_id:
            failures.append(f"派单未返回任务标识：{created}")

        if not await wait_until(lambda: bool(journal.completed()), budget):
            failures.append(f"{budget:g}s 内未完成终态回报；事件={journal.events}")
        else:
            for tid in journal.completed():
                order = [kind for kind, cur in journal.events if cur == tid]
                terminal_at = min(order.index(k) for k in order if k in TERMINAL)
                ok = order.index("running") < order.index("execute") < terminal_at
                print(f"[{client_type}] 任务 {tid} 事件序列={order} 顺序正确={ok}")
                if not ok:
                    failures.append(f"回报顺序错误：{order}")
            print(f"[{client_type}] 终态={[k for k, _ in journal.events if k in TERMINAL]}")

    # 重启不重放
    restarted_worker, restarted = _phase(
        settings, workspace, state_dir, worker_id, credential, client_type
    )
    async with restarted_worker:
        if not restarted_worker.is_connected:
            failures.append("重启后未能重新连接平台")
        else:
            await asyncio.sleep(observe)
    replayed = {tid for kind, tid in restarted.events if kind == "execute"}
    overlap = replayed & journal.completed()
    print(f"[{client_type}] 重启后重放={sorted(replayed)} 与已完成重叠={sorted(overlap)}")
    if overlap:
        failures.append(f"重启后重放了已完成任务：{sorted(overlap)}")

    if failures:
        for item in failures:
            print(f"[{client_type}] FAIL {item}")
        return 1
    print(f"[{client_type}] PASS 全链路通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
