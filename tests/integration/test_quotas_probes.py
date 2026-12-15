"""联调 #10：配额/积分预检、服务通道 401 矩阵与健康探针（计划 7.2，Phase 11 AL）。

前置条件：基础三变量。服务通道部分另需 TAIYIFLOW_EXTERNAL_JWT（经 Dashserv 接口
申请的网关 JWT 或服务账号 Bearer），未设置时跳过。服务通道地址从 TAIYIFLOW_BASE_URL
推导（尾段 /taiyi/composer → /taiyi/backend），可选 TAIYIFLOW_SERVICE_BASE_URL 覆盖。
预期：/health 与 /api/health_check 需要登录态（匿名访问被网关拦截为 302/401）；
无效凭证在受保护端点得到 401；配额与积分接口返回结构化对象；服务配置中的并发与子任务上限可读。
会话并发守卫需把上限调到 1 后人工观察，不在本脚本范围。
"""

from __future__ import annotations

import pytest

from taiyiagent import ApiError, TaiyiAgent
from taiyiagent.transport import PlatformProbeClient, RestClient, resolve_service_base_url
from tests.integration.support import IntegrationSettings, optional

pytestmark = pytest.mark.integration


async def test_probes_reachable_and_protected_endpoint_rejects_invalid_key(
    settings: IntegrationSettings,
) -> None:
    """健康探针需要登录态；匿名访问被网关拦截（302 重定向或 401）。"""
    rest = RestClient(settings.base_url, api_key="invalid-it-key")
    try:
        probes = PlatformProbeClient(rest)
        # /health 和 /api/health_check 需要登录态，匿名访问应被拦截
        with pytest.raises(ApiError) as health_caught:
            await probes.health()
        assert health_caught.value.status_code in (302, 401), (
            f"/health 匿名访问应被拦截，实际: {health_caught.value.status_code}"
        )
        with pytest.raises(ApiError) as health_check_caught:
            await probes.health_check()
        assert health_check_caught.value.status_code in (302, 401), (
            f"/api/health_check 匿名访问应被拦截，实际: {health_check_caught.value.status_code}"
        )
        # 受保护端点用无效凭证应得到 401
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
    # max_parallelism_subtask=0 是合法禁用值，None 表示未配置
    assert parallelism is None or parallelism >= 0


async def test_service_channel_accepts_valid_jwt_and_rejects_invalid_key(
    settings: IntegrationSettings,
) -> None:
    """服务通道（/taiyi/backend）需要网关 JWT 或服务账号 Bearer；SSO 令牌无法通过。"""
    jwt_token = optional("TAIYIFLOW_EXTERNAL_JWT") or pytest.skip(
        "需要 TAIYIFLOW_EXTERNAL_JWT（经 Dashserv 接口申请的网关 JWT 或服务账号 Bearer）"
    )
    # 服务通道地址从 base_url 推导；可选 TAIYIFLOW_SERVICE_BASE_URL 覆盖
    service_base_url = resolve_service_base_url(
        settings.base_url, optional("TAIYIFLOW_SERVICE_BASE_URL")
    )

    valid = RestClient(service_base_url, api_key=jwt_token)
    try:
        assert await PlatformProbeClient(valid).version(), (
            "有效 JWT 经服务通道应可访问 /api/v1/version"
        )
    finally:
        await valid.aclose()

    invalid = RestClient(service_base_url, api_key="invalid-it-key")
    try:
        with pytest.raises(ApiError) as caught:
            await PlatformProbeClient(invalid).version()
        assert caught.value.status_code == 401, "服务通道对无效凭证应返回 401"
    finally:
        await invalid.aclose()
