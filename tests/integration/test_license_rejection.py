"""联调 #11：授权到期/未生效与终端超限的识别与处置（计划 7.2，Phase 12）。

前置条件：基础三变量（用于 license 预检用例）。拒绝路径需要另外的环境，未设置时跳过：
- TAIYIFLOW_IT_LICENSE_EXPIRED_BASE_URL / TAIYIFLOW_IT_LICENSE_EXPIRED_API_KEY，可选
  TAIYIFLOW_IT_LICENSE_EXPIRED_FLOW_ID（缺省用 TAIYIFLOW_FLOW_ID）：授权已到期或未生效的平台。
- TAIYIFLOW_IT_LICENSE_TERMINAL_BASE_URL / TAIYIFLOW_IT_LICENSE_TERMINAL_API_KEY：
  终端数已达上限的平台。
预期：REST 为 ApiError(403)；对话为 LicenseExpiredError 或 close 4003 且会话进入 ERROR；
AUTO 策略下也不触发重试或恢复 start；协同终端超限回调 LicenseTerminalLimitError。
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from taiyiagent import (
    ApiError,
    LicenseExpiredError,
    LicenseTerminalLimitError,
    SessionState,
    StreamEvent,
    TaiyiAgent,
    TransportError,
)
from taiyiagent.collaboration import ROLE_COLLABORATION_WORKER, CollaborationPlugin
from taiyiagent.transport import RestClient, StreamClosedError
from tests.integration.conftest import IntegrationSettings
from tests.integration.support import build_agent, consume, optional, wait_until

pytestmark = pytest.mark.integration

TERMINAL_ENV = "TAIYIFLOW_IT_LICENSE_TERMINAL_BASE_URL / TAIYIFLOW_IT_LICENSE_TERMINAL_API_KEY"


def _expired_settings() -> IntegrationSettings:
    base_url = optional("TAIYIFLOW_IT_LICENSE_EXPIRED_BASE_URL") or pytest.skip(
        "需要授权已到期/未生效的平台：TAIYIFLOW_IT_LICENSE_EXPIRED_BASE_URL 与 _API_KEY"
    )
    api_key = optional("TAIYIFLOW_IT_LICENSE_EXPIRED_API_KEY") or pytest.skip(
        "需要 TAIYIFLOW_IT_LICENSE_EXPIRED_API_KEY"
    )
    flow_id = optional("TAIYIFLOW_IT_LICENSE_EXPIRED_FLOW_ID") or optional("TAIYIFLOW_FLOW_ID")
    if not flow_id:
        pytest.skip("需要 TAIYIFLOW_IT_LICENSE_EXPIRED_FLOW_ID 或 TAIYIFLOW_FLOW_ID")
    return IntegrationSettings(base_url, api_key, flow_id)


async def test_license_summary_precheck(agent: TaiyiAgent) -> None:
    summary = (await agent.get_service_config()).license()
    if summary is None or summary.end_time is None:
        return
    end_time = summary.end_time
    if end_time.tzinfo is None:
        end_time = end_time.replace(tzinfo=UTC)
    assert end_time > datetime.now(UTC), "平台授权已到期，正常联调环境不可用"


async def test_expired_license_rest_returns_403() -> None:
    settings = _expired_settings()
    rest = RestClient(settings.base_url, api_key=settings.api_key)
    try:
        with pytest.raises(ApiError) as caught:
            await rest.post(f"/api/v1/run/{settings.flow_id}", {})
        assert caught.value.status_code == 403, "授权拒绝应为 403"
    finally:
        await rest.aclose()


async def test_expired_license_chat_fails_without_retry_or_recovery(
    workspace: Path, time_budget: float
) -> None:
    settings = _expired_settings()
    async with build_agent(settings, workspace, recovery_policy="auto") as agent:
        session = agent.session()
        events: list[StreamEvent] = []
        raised: BaseException | None = None
        try:
            await consume(session.chat("你好"), time_budget, events.append)
        except TransportError as exc:
            raised = exc

        assert _is_license_rejection(raised, events), f"未识别为授权拒绝：{raised!r}"
        assert session.state is SessionState.ERROR
        # 首次 start 计 1 代；授权拒绝后不得再进入恢复/重启（>1）。
        assert session.run_context.recovery_generation <= 1, "授权拒绝后不得进入恢复流程"


async def test_terminal_limit_stops_collaboration_reconnect(time_budget: float) -> None:
    base_url = optional("TAIYIFLOW_IT_LICENSE_TERMINAL_BASE_URL") or pytest.skip(
        f"需要终端数已达上限的平台：{TERMINAL_ENV}"
    )
    api_key = optional("TAIYIFLOW_IT_LICENSE_TERMINAL_API_KEY") or pytest.skip(
        f"需要终端数已达上限的平台：{TERMINAL_ENV}"
    )
    errors: list[BaseException] = []
    plugin = CollaborationPlugin(
        base_url,
        access_token=lambda: api_key,
        role=ROLE_COLLABORATION_WORKER,
        client_id="it-license-terminal",
    )
    plugin.on_connection_error(errors.append)
    await plugin.start()
    try:
        if not await wait_until(lambda: bool(errors), time_budget):
            pytest.fail("预算内未收到连接错误；请确认该平台的终端数确实已达上限")
        assert not plugin.is_running(), "终端超限后不得继续重连"
    finally:
        await plugin.aclose()
    assert isinstance(errors[0], LicenseTerminalLimitError)


def _is_license_rejection(raised: BaseException | None, events: list[StreamEvent]) -> bool:
    if isinstance(raised, LicenseExpiredError):
        return True
    if isinstance(raised, StreamClosedError) and raised.close_code == 4003:
        return True
    return any(event.error_type == "license_expired" for event in events)
