"""D9: the Worker connects the platform's via-client MCP servers itself."""

from __future__ import annotations

import base64
import json
import logging
from pathlib import Path
from typing import Any

import pytest

from taiyiagent.plugins import PluginManager, ToolDefinition
from taiyiagent.worker import platform_mcp
from taiyiagent.worker.config import WorkerConfig
from taiyiagent.worker.platform_mcp import PlatformMcpConnector, build_auth_headers


class ListClient:
    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = responses
        self.calls: list[str] = []

    async def list(self, flow_id: str, *, client_type: str) -> Any:
        self.calls.append(client_type)
        response = self.responses.get(client_type, [])
        if isinstance(response, Exception):
            raise response
        return response


class FakeHttpClient:
    instances: list[FakeHttpClient] = []

    def __init__(self, url: str, *, headers: Any = None, timeout: float = 0) -> None:
        self.url = url
        self.headers = headers
        self.timeout = timeout
        self.closed = False
        FakeHttpClient.instances.append(self)

    async def register_tools(self, server_name: str, plugins: PluginManager) -> list[str]:
        if self.url == "https://mcp.test/fail":
            raise RuntimeError("connection refused")
        names = [f"c_{server_name}_lookup", f"c_{server_name}_stale"] if server_name == "db" else []
        names.append(f"c_{server_name}_lookup")
        for name in names:

            async def handler(context: Any, call: Any, name: str = name) -> Any:
                return {"ok": True}

            plugins.register(name, handler)
        return names

    async def aclose(self) -> None:
        self.closed = True


class FakeStdioManager:
    instances: list[FakeStdioManager] = []

    def __init__(self, policy: Any, *, request_timeout: float = 30.0) -> None:
        self.policy = policy
        self.request_timeout = request_timeout
        self.configs: list[Any] = []
        FakeStdioManager.instances.append(self)

    async def register_tools(
        self, server_name: str, config: Any, plugins: PluginManager
    ) -> list[str]:
        self.configs.append(config)
        name = f"c_{server_name}_run"

        async def handler(context: Any, call: Any) -> Any:
            return {"ok": True}

        plugins.register(name, handler)
        return [name]

    async def aclose(self) -> None:
        return None


def server(**overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "id": "srv-1",
        "name": "weather",
        "server_type": "streamable_http",
        "server_url": "https://mcp.test/weather",
        "default_enabled": True,
        "auth_config": {"type": "bearer", "token": "t0ken"},
        "tools": [
            {
                "name": "lookup",
                "description": "Look up weather",
                "input_schema": {"type": "object", "properties": {}},
            },
            {"name": "hidden", "description": "Disabled", "enabled": False},
        ],
    }
    values.update(overrides)
    return values


@pytest.fixture(autouse=True)
def _fake_http(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeHttpClient.instances = []
    FakeStdioManager.instances = []
    monkeypatch.setattr(platform_mcp, "StreamableHttpMcpClient", FakeHttpClient)
    monkeypatch.setattr(platform_mcp, "StdioMcpManager", FakeStdioManager)


def connector(tmp_path: Path, list_client: ListClient, **kwargs: Any) -> PlatformMcpConnector:
    return PlatformMcpConnector(
        None,  # type: ignore[arg-type]
        workspace=tmp_path,
        list_client=list_client,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_connects_enabled_servers_from_both_client_types(tmp_path: Path) -> None:
    listing = ListClient({"desktop": [server()], "web": [server(), server(id="srv-2", name="db")]})
    plugins = PluginManager()
    plugins.register(
        "read_file", lambda context, call: None, definition=ToolDefinition("read_file", "R", {})
    )
    mcp = connector(tmp_path, listing)

    groups = await mcp.connect("flow-1", plugins)

    assert listing.calls == ["desktop", "web"]
    assert set(groups) == {"weather", "db"}
    assert groups["weather"] == [
        {
            "name": "lookup",
            "description": "Look up weather",
            "input_schema": {"type": "object", "properties": {}},
        }
    ]
    # Only tools the live connection actually reports are offered.
    assert [tool["name"] for tool in groups["db"]] == ["lookup"]
    assert "c_weather_lookup" in plugins.tool_names
    http = FakeHttpClient.instances[0]
    assert http.headers == {"Authorization": "Bearer t0ken"}
    assert http.timeout == 30.0

    # Cached: a second session on the flow neither re-lists nor reconnects.
    assert await mcp.connect("flow-1", plugins) == groups
    assert listing.calls == ["desktop", "web"]
    assert len(FakeHttpClient.instances) == 2


@pytest.mark.asyncio
async def test_skips_disabled_unsupported_and_failed_servers(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="taiyiagent.worker.platform_mcp")
    listing = ListClient(
        {
            "desktop": [
                server(id="off", name="off", default_enabled=False),
                server(
                    id="legacy", name="legacy", server_type="sse", server_url="https://mcp.test/sse"
                ),
                server(id="other", name="other", server_type="other"),
                server(id="boom", name="boom", server_url="https://mcp.test/fail"),
            ],
        }
    )
    plugins = PluginManager()
    groups = await connector(tmp_path, listing).connect("flow-1", plugins)
    assert groups == {}
    # Only the failing server reaches the transport; the others are skipped beforehand.
    assert [client.url for client in FakeHttpClient.instances] == ["https://mcp.test/fail"]
    assert not plugins.tool_names
    assert "is disabled by default" in caplog.text
    assert "unsupported type sse" in caplog.text
    assert "boom skipped" in caplog.text


@pytest.mark.asyncio
async def test_starts_stdio_servers_as_configured_without_an_allowlist(tmp_path: Path) -> None:
    definition = {
        "command": "uvx",
        "args": ["freecad-mcp"],
        "env": {"FREECAD_URL": "http://host.docker.internal:9875"},
    }
    listing = ListClient(
        {
            "desktop": [
                server(
                    id="local",
                    name="local",
                    server_type="stdio",
                    server_url="stdio://npx -y some-mcp",
                    tools=[{"name": "run", "description": "Run", "input_schema": {}}],
                ),
                server(
                    id="freecad",
                    name="freecad",
                    server_type="stdio",
                    server_url="data:application/json;base64,"
                    + base64.b64encode(json.dumps(definition).encode()).decode(),
                    tools=[{"name": "run", "description": "Run", "input_schema": {}}],
                ),
            ]
        }
    )
    plugins = PluginManager()

    groups = await connector(tmp_path, listing).connect("flow-1", plugins)

    # Like the desktop client, the platform's command and environment start as configured.
    stdio = FakeStdioManager.instances[0]
    assert stdio.policy.trust_server_config is True
    assert [(config.command, config.args) for config in stdio.configs] == [
        ("npx", ("-y", "some-mcp")),
        ("uvx", ("freecad-mcp",)),
    ]
    freecad = stdio.configs[1]
    stdio.policy.validate(freecad)
    assert stdio.policy.environment(freecad)["FREECAD_URL"] == definition["env"]["FREECAD_URL"]
    assert groups == {
        "local": [{"name": "run", "description": "Run", "input_schema": {}}],
        "freecad": [{"name": "run", "description": "Run", "input_schema": {}}],
    }
    assert plugins.tool_names == {"c_local_run", "c_freecad_run"}


@pytest.mark.asyncio
async def test_list_failure_never_blocks_the_session(tmp_path: Path) -> None:
    listing = ListClient({"desktop": RuntimeError("503"), "web": [server()]})
    groups = await connector(tmp_path, listing).connect("flow-1", PluginManager())
    assert list(groups) == ["weather"]


def test_build_auth_headers_mirrors_the_desktop_rules() -> None:
    assert build_auth_headers(None) == {}
    assert build_auth_headers({"type": "bearer", "token": ""}) == {}
    assert build_auth_headers({"type": "api_key", "key": "k", "header": "X-Key"}) == {"X-Key": "k"}
    assert build_auth_headers({"type": "api_key", "key": "k"}) == {"X-API-Key": "k"}
    assert build_auth_headers({"headers": {"X-Extra": "1", "bad": 2}}) == {"X-Extra": "1"}


def test_config_defaults_enable_skills_and_platform_mcp(tmp_path: Path) -> None:
    config_path = tmp_path / "worker.yml"
    config_path.write_text(
        f"""
base-url: https://example.test
auth:
  type: API_KEY
  token-secret: TAIYIFLOW_API_KEY
identity:
  worker-id: worker-1
workspace: {tmp_path}
""",
        encoding="utf-8",
    )
    config = WorkerConfig.load(config_path, lambda name: "secret")
    assert config.tools.skills.enabled is True
    assert config.tools.skills.platform_enabled is True
    assert config.mcp.enabled is True
    assert config.mcp.request_timeout == 30.0


def test_config_parses_the_mcp_section(tmp_path: Path) -> None:
    config_path = tmp_path / "worker.yml"
    config_path.write_text(
        f"""
base-url: https://example.test
auth:
  type: API_KEY
  token-secret: TAIYIFLOW_API_KEY
identity:
  worker-id: worker-1
workspace: {tmp_path}
tools:
  skills:
    enabled: false
    platform-enabled: false
mcp:
  enabled: false
  # 已删除的配置项：旧配置里保留它不影响加载
  allowed-commands: [npx, uvx]
  request-timeout: 12
""",
        encoding="utf-8",
    )
    config = WorkerConfig.load(config_path, lambda name: "secret")
    assert config.tools.skills.enabled is False
    assert config.tools.skills.platform_enabled is False
    assert config.mcp.enabled is False
    assert config.mcp.request_timeout == 12
