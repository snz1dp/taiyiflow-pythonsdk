"""联调 #13：浏览器 Chromium 基础操作与网络策略（计划 7.2）。

前置条件：基础三变量；已安装可选依赖 playwright 及 Chromium（缺失时整文件跳过）；可访问
TAIYIFLOW_IT_BROWSER_HOST 指向的站点（缺省 example.com）。本脚本不依赖 Flow 下发工具调用，
直接执行浏览器运行时注册的工具。
预期：建标签、导航、读取文本与截图可用，截图落在会话 workspace；未加入白名单的私有/本机地址被拦截。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from taiyiagent import BrowserMode, BrowserSettings, ToolCall, ToolExecutionContext, ToolResult
from taiyiagent.browser import BrowserNetworkPolicy
from tests.integration.conftest import IntegrationSettings
from tests.integration.support import build_agent, optional

pytestmark = pytest.mark.integration

pytest.importorskip("playwright", reason="browser extra is required")

TOOL_PREFIX = "taiyiflow-in-chrome__"
LOCAL_URL = "http://127.0.0.1:9/"
BLOCKED = "private or local"


def _host() -> str:
    return optional("TAIYIFLOW_IT_BROWSER_HOST") or "example.com"


async def test_network_policy_blocks_private_addresses_unless_allowlisted() -> None:
    """纯 SDK 前置检查，不触网。"""
    strict = BrowserNetworkPolicy(
        BrowserSettings(mode=BrowserMode.HEADLESS, allowed_hosts=frozenset({_host()}))
    )
    assert await strict.is_allowed(f"https://{_host()}/")
    assert not await strict.is_allowed(LOCAL_URL)
    assert not await strict.is_allowed("file:///etc/passwd")

    relaxed = BrowserNetworkPolicy(
        BrowserSettings(mode=BrowserMode.HEADLESS, allowed_cidrs=frozenset({"127.0.0.0/8"}))
    )
    assert await relaxed.is_allowed(LOCAL_URL)


async def test_chromium_navigates_reads_and_screenshots(
    settings: IntegrationSettings, workspace: Path, time_budget: float
) -> None:
    browser = BrowserSettings(
        mode=BrowserMode.HEADLESS, allowed_hosts=frozenset({_host()}), action_timeout=time_budget
    )
    async with build_agent(
        settings, workspace, enable_builtin_tools=False, browser_settings=browser
    ) as agent:
        assert agent.browser_runtime is not None, "未注册浏览器运行时"
        context = ToolExecutionContext(
            session_id=agent.session().session_id, flow_id=agent.flow_id, workspace=workspace
        )

        async def run(action: str, **arguments: object) -> ToolResult:
            return await agent.plugins.execute(
                context, ToolCall(id=f"it-{action}", name=TOOL_PREFIX + action, arguments=arguments)
            )

        created = await run("tabs_create", url=f"https://{_host()}/")
        assert created.success, f"tabs_create 失败：{created.error}"

        text = await run("read_text")
        assert text.success, f"read_text 失败：{text.error}"
        assert isinstance(text.result, dict) and str(text.result["text"]).strip()

        shot = await run("screenshot")
        assert shot.success, f"screenshot 失败：{shot.error}"
        assert isinstance(shot.result, dict)
        assert (workspace / str(shot.result["path"])).is_file(), "截图未写入会话 workspace"

        blocked = await run("navigate", url=LOCAL_URL)
        assert not blocked.success
        assert BLOCKED in (blocked.error or ""), f"本机地址未被网络策略拦截：{blocked.error}"
