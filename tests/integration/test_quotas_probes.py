"""联调 #10：配额/积分预检、Dashserv 网关 401 矩阵与免鉴权探针（计划 7.2，Phase 11 AL）。

前置条件：基础三变量。Dashserv 部分另需 TAIYIFLOW_IT_DASHSERV_BASE_URL 与
TAIYIFLOW_IT_DASHSERV_API_KEY（经网关接入的有效凭证），未设置时跳过。
预期：/health 与 /api/health_check 免鉴权可达；无效凭证在受保护端点得到 401；配额与积分接口返回
结构化对象；服务配置中的并发与子任务上限可读。
会话并发守卫需把上限调到 1 后人工观察，不在本脚本范围。
"""

from __future__ import annotations

import pytest

from taiyiagent import ApiError, TaiyiAgent
from taiyiagent.transport import PlatformProbeClient, RestClient
from tests.integration.conftest import IntegrationSettings
from tests.integration.support import optional

pytestmark = pytest.mark.integration


async def test_probes_reachable_and_protected_endpoint_rejects_invalid_key(
    settings: IntegrationSettings,
) -> None:
    rest = RestClient(settings.base_url, api_key="invalid-it-key")
    try:
        probes = PlatformProbeClient(rest)
        assert await probes.health(), "/health 应免鉴权可达"
        assert await probes.health_check(), "/api/health_check 应免鉴权可达"
        with pytest.raises(ApiError) as caught:
            await probes.version()
        assert caught.value.status_code == 401, "无效凭证应得到 401"
    finally:
        await rest.aclose()


async def test_quota_and_credit_preflight(agent: TaiyiAgent) -> None:
    quota = await agent.quota_credits.current_usage()
    assert isinstance(quota, dict)
    check = await agent.quota_credits.check_quota(1)
    assert isinstance(check, dict)
    balance = await agent.quota_credits.balance()
    assert isinstance(balance, dict)


async def test_service_config_limits_are_readable(agent: TaiyiAgent) -> None:
    config = await agent.get_service_config()
    assert isinstance(config.client_max_session_concurrency(), int)
    parallelism = config.max_parallelism_subtask()
    assert parallelism is None or parallelism >= 1


async def test_dashserv_gateway_accepts_valid_key_and_rejects_invalid_key(
    settings: IntegrationSettings,
) -> None:
    base_url = optional("TAIYIFLOW_IT_DASHSERV_BASE_URL") or pytest.skip(
        "需要 TAIYIFLOW_IT_DASHSERV_BASE_URL 与 TAIYIFLOW_IT_DASHSERV_API_KEY"
    )
    api_key = optional("TAIYIFLOW_IT_DASHSERV_API_KEY") or pytest.skip(
        "需要 TAIYIFLOW_IT_DASHSERV_API_KEY"
    )

    valid = RestClient(base_url, api_key=api_key)
    try:
        assert await PlatformProbeClient(valid).version(), "有效凭证经网关应可访问 /api/v1/version"
    finally:
        await valid.aclose()

    invalid = RestClient(base_url, api_key="invalid-it-key")
    try:
        with pytest.raises(ApiError) as caught:
            await PlatformProbeClient(invalid).version()
        assert caught.value.status_code == 401, "网关对无效调用身份应返回 401"
    finally:
        await invalid.aclose()
