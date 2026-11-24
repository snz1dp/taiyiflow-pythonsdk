"""联调 #14：Streamable HTTP MCP（计划 7.2）。

前置条件：TAIYIFLOW_IT_MCP_URL（Streamable HTTP MCP 服务地址）；需要鉴权时设置
TAIYIFLOW_IT_MCP_TOKEN_ENV，其值为「存放 Bearer 令牌的环境变量名」（脚本不打印令牌）；
服务需至少暴露一个工具，且 TAIYIFLOW_IT_MCP_TOOL 可选指定用于调用的工具名（缺省取列表首项）。
预期：initialize 只发送一次；工具可列出、注册并调用；被取消的调用不会被自动重放。
"""

from __future__ import annotations

import asyncio
import json
import os

import httpx
import pytest

from taiyiagent import PluginManager
from taiyiagent.mcp import StreamableHttpMcpClient

pytestmark = pytest.mark.integration

TOOL_CALL = "tools/call"


def _server_url() -> str:
    value = os.environ.get("TAIYIFLOW_IT_MCP_URL", "").strip()
    if not value:
        pytest.skip("需要 TAIYIFLOW_IT_MCP_URL（Streamable HTTP MCP 服务地址）")
    return value


def _headers() -> dict[str, str]:
    name = os.environ.get("TAIYIFLOW_IT_MCP_TOKEN_ENV", "").strip()
    token = os.environ.get(name, "").strip() if name else ""
    return {"Authorization": f"Bearer {token}"} if token else {}


def _counting_client(methods: list[str]) -> httpx.AsyncClient:
    async def record(request: httpx.Request) -> None:
        if request.method != "POST":
            return
        body = json.loads(await request.aread())
        if isinstance(body, dict) and isinstance(body.get("method"), str):
            methods.append(str(body["method"]))

    return httpx.AsyncClient(
        timeout=httpx.Timeout(60.0, connect=10.0),
        follow_redirects=False,
        event_hooks={"request": [record]},
    )


async def _client() -> tuple[StreamableHttpMcpClient, httpx.AsyncClient, list[str]]:
    methods: list[str] = []
    http = _counting_client(methods)
    client = StreamableHttpMcpClient(_server_url(), headers=_headers(), client=http)
    return client, http, methods


async def test_initialize_once_and_tools_are_listed_registered_and_called() -> None:
    client, http, methods = await _client()
    try:
        tools = await client.list_tools()
        assert tools, "MCP 服务未暴露任何工具"
        assert methods.count("initialize") == 1

        registered = await client.register_tools("it", PluginManager())
        assert registered and all(name.startswith("c_it_") for name in registered)

        target = os.environ.get("TAIYIFLOW_IT_MCP_TOOL", "").strip() or tools[0].name
        assert await client.call_tool(target, {}) is not None
        await client.list_tools()
        assert methods.count("initialize") == 1, "initialize 被重复发送"
        assert methods.count(TOOL_CALL) == 1
    finally:
        await client.aclose()
        await http.aclose()


async def test_cancelled_call_is_not_replayed() -> None:
    client, http, methods = await _client()
    try:
        tools = await client.list_tools()
        target = os.environ.get("TAIYIFLOW_IT_MCP_TOOL", "").strip() or tools[0].name
        pending = asyncio.create_task(client.call_tool(target, {}))
        await asyncio.sleep(0)
        pending.cancel()
        with asyncio.suppress(asyncio.CancelledError):
            await pending
        await asyncio.sleep(1)
        assert methods.count(TOOL_CALL) <= 1, "被取消的调用被重放"
    finally:
        await client.aclose()
        await http.aclose()
