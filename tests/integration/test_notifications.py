"""联调 #8：平台通知投递与已读同步、跨实例恢复通知、死信平台对账（计划 7.2，Phase 11 AI）。

前置条件：基础三变量。REST 用例会把最早一条未读通知标记为已读（改动平台侧已读状态）。
推送与跨实例恢复两部分需要操作者配合，仅在设置对应变量时执行：
- TAIYIFLOW_IT_NOTIFICATION_WAIT（秒）：等待期间由平台向当前用户发送一条通知。
- TAIYIFLOW_IT_RESUME_CLIENT_ID 与 TAIYIFLOW_IT_RESUME_WAIT（秒）：用同一 client_id 在另一实例
  暂停一个 agent loop 会话并在平台触发恢复，本实例应收到恢复请求。
预期：通知可拉取、可回执；长连接能收到推送与恢复请求；死信对账返回已裁决数量且不重放工具。
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest

from taiyiagent.collaboration import ROLE_COLLABORATION_WORKER, CollaborationPlugin
from tests.integration.conftest import IntegrationSettings
from tests.integration.support import build_agent, optional, wait_until

pytestmark = pytest.mark.integration


def _seconds(name: str) -> float:
    return float(optional(name) or 0)


async def test_recent_notifications_mark_read_and_dead_letter_reconciliation(
    settings: IntegrationSettings, workspace: Path
) -> None:
    async with build_agent(settings, workspace) as agent:
        deliveries = await agent.notifications.recent(20)
        unread = [item for item in deliveries if item.notification_id and not item.read]
        if unread:
            target = unread[0]
            assert target.notification_id is not None
            result = await agent.notifications.mark_read(target.notification_id)
            assert result.notification_id == target.notification_id
            assert result.read_at
            refreshed = {
                item.notification_id: item for item in await agent.notifications.recent(20)
            }
            assert refreshed[target.notification_id].read, "已读状态未在平台侧同步"
        resolved = await agent.reconcile_dead_letters()
    assert isinstance(resolved, int)


def _plugin(settings: IntegrationSettings, client_id: str) -> CollaborationPlugin:
    return CollaborationPlugin(
        settings.base_url,
        access_token=lambda: settings.api_key,
        role=ROLE_COLLABORATION_WORKER,
        client_id=client_id,
    )


async def _assert_connected(plugin: CollaborationPlugin, budget: float) -> None:
    if not await wait_until(plugin.is_connected, budget):
        pytest.fail("协同长连接在预算内未建立")


async def test_notification_is_pushed_over_collaboration_socket(
    settings: IntegrationSettings,
) -> None:
    budget = _seconds("TAIYIFLOW_IT_NOTIFICATION_WAIT")
    if budget <= 0:
        pytest.skip("设置 TAIYIFLOW_IT_NOTIFICATION_WAIT（秒）后执行，需操作者在此期间发送通知")
    received: list[dict[str, Any]] = []
    plugin = _plugin(settings, str(uuid.uuid4()))
    plugin.on_notification(lambda payload: received.append(payload))
    await plugin.start()
    try:
        await _assert_connected(plugin, budget)
        if not await wait_until(lambda: bool(received), budget):
            pytest.fail("预算内未收到通知推送；请确认通知目标用户与当前 API Key 一致")
    finally:
        await plugin.aclose()
    assert received[0]


async def test_cross_instance_resume_request_is_delivered(settings: IntegrationSettings) -> None:
    client_id = optional("TAIYIFLOW_IT_RESUME_CLIENT_ID") or pytest.skip(
        "需要 TAIYIFLOW_IT_RESUME_CLIENT_ID（另一实例暂停会话所用的 client_id）"
    )
    budget = _seconds("TAIYIFLOW_IT_RESUME_WAIT")
    if budget <= 0:
        pytest.skip("设置 TAIYIFLOW_IT_RESUME_WAIT（秒）后执行，需操作者在平台触发恢复")
    received: list[object] = []
    plugin = _plugin(settings, client_id)
    plugin.on_resume_requested(lambda request: received.append(request))
    await plugin.start()
    try:
        await _assert_connected(plugin, budget)
        if not await wait_until(lambda: bool(received), budget):
            pytest.fail("预算内未收到恢复请求；请确认触发恢复的会话属于同一 client_id")
    finally:
        await plugin.aclose()
    assert received
