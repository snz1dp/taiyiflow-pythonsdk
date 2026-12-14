"""联调 #5：协同任务接收、running/终态回报、断线重连与平台状态对账（计划 7.2）。

前置条件：基础三变量之外还需 TAIYIFLOW_IT_WORKER_ID（平台已登记的 workerId）；用例运行期间由
操作者在平台上向该 workerId 下发至少一个协同任务。可选 TAIYIFLOW_IT_RESTART_OBSERVE_SECONDS
（重启后观察是否重放的秒数，默认 20）。
预期：先回报 running 再执行 handler；终态回报成功；同一 state_dir 重启后不重放已完成任务。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from uuid import uuid4

import pytest

from tests.integration.conftest import IntegrationSettings
from tests.integration.support import build_agent, merged_credential_headers, optional, wait_until

pytest.importorskip("cryptography", reason="worker extra is required")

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

pytestmark = pytest.mark.integration

NO_TASK = (
    "预算内没有任务执行完成；请由平台向 TAIYIFLOW_IT_WORKER_ID 指定的 worker 下发协同任务后重跑"
)
TERMINAL = {"success", "failure", "cancelled"}


class _AcceptIdentity:
    def validate(
        self, identity: WorkerIdentity, role: WorkerRole, abilities: frozenset[Ability]
    ) -> None:
        return None


class _Journal:
    """自定义 task handler 兼回报拦截：按发生顺序记录事件，并照常向平台回报。"""

    def __init__(self, platform: PlatformTaskReporter) -> None:
        self._platform = platform
        self.events: list[tuple[str, str]] = []

    async def execute(
        self, task: TaskDispatch, progress: Callable[[JsonValue], Awaitable[None]]
    ) -> JsonValue:
        self.events.append(("execute", task.task_id))
        await progress({"stage": "it-handler"})
        return {"task_id": task.task_id, "handled": True}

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


def _worker_id() -> str:
    return optional("TAIYIFLOW_IT_WORKER_ID") or pytest.skip(
        "需要 TAIYIFLOW_IT_WORKER_ID（平台已登记的 workerId）"
    )


def _phase(
    settings: IntegrationSettings, workspace: Path, state_dir: Path, worker_id: str
) -> tuple[DigitalWorker, _Journal]:
    """一次 Worker 生命周期：handler、回报器与 Worker 共用同一个认证对象。

    配置了 TAIYIFLOW_IT_PRINCIPAL_CREDENTIAL（tyac- 接入凭证）时叠加
    X-Taiyi-Principal-Credential 头（联调项 #22）：后端对 assistant/agentbot
    主体连接强制要求接入凭证，SSO 会话令牌不覆盖该链路。
    """
    auth = WorkerAuth.api_key(settings.api_key)
    credential_headers = merged_credential_headers()
    if credential_headers:
        auth = auth.with_principal_credential(credential_headers["X-Taiyi-Principal-Credential"])
    journal = _Journal(PlatformTaskReporter(settings.base_url, auth))
    worker = DigitalWorker(
        base_url=settings.base_url,
        auth=auth,
        workspace=workspace,
        identity=WorkerIdentity(worker_id, "taiyiflow-it-worker"),
        client_id=worker_id,
        device_id=worker_id + "-dev",
        client_type="desktop",
        abilities=frozenset({Ability.files()}),
        identity_validator=_AcceptIdentity(),
        state_dir=state_dir,
        task_handler=journal,
        task_reporter=journal,
        enable_builtin_tools=False,
    )
    return worker, journal


async def test_dispatched_task_reports_running_first_and_restart_does_not_replay(
    settings: IntegrationSettings, workspace: Path, time_budget: float
) -> None:
    observe = float(optional("TAIYIFLOW_IT_RESTART_OBSERVE_SECONDS") or 20)
    state_dir = workspace.parent / "state"
    # 缺省用随机 workerId 并由脚本经 REST 自行下发任务（fail_if_offline 立即
    # WS 派发，2026-12-03 联调实证）；显式 TAIYIFLOW_IT_WORKER_ID 时保留
    # 由操作者在平台下发任务的原口径。
    explicit_worker = optional("TAIYIFLOW_IT_WORKER_ID")
    worker_id = explicit_worker or f"py-it-worker-{uuid4().hex[:10]}"

    worker, journal = _phase(settings, workspace, state_dir, worker_id)
    async with worker:
        assert worker.is_connected
        if explicit_worker is None:
            driver = build_agent(settings, workspace.parent / "driver-ws")
            async with driver:
                created = await driver.collaboration_tasks.create(
                    {
                        "task_kind": "remote_task",
                        "delivery_policy": "fail_if_offline",
                        "target_client_id": worker_id,
                        "command_payload": {"prompt": "it-collaboration-roundtrip"},
                    }
                )
                assert isinstance(created, dict) and (created.get("id") or created.get("task_id"))
        if not await wait_until(lambda: bool(journal.completed()), time_budget):
            pytest.fail(NO_TASK)

    assert journal.completed(), "任务执行完成但没有终态回报"
    for task_id in journal.completed():
        order = [kind for kind, current in journal.events if current == task_id]
        terminal_at = min(order.index(kind) for kind in order if kind in TERMINAL)
        assert order.index("running") < order.index("execute") < terminal_at, (
            f"任务 {task_id} 的回报顺序错误：{order}"
        )

    worker, restarted = _phase(settings, workspace, state_dir, worker_id)
    async with worker:
        assert worker.is_connected, "重启后未能重新连接平台"
        await asyncio.sleep(observe)

    replayed = {task_id for kind, task_id in restarted.events if kind == "execute"}
    assert not replayed & journal.completed(), "重启后重放了已完成的任务"
