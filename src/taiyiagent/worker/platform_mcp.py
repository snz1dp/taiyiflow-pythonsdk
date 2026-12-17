from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..errors import redact
from ..mcp.http import StreamableHttpMcpClient
from ..mcp.stdio import StdioMcpManager, StdioMcpPolicy, StdioMcpServerConfig
from ..transport import McpServerClient, RestClient

log = logging.getLogger(__name__)

# The Worker replaces the desktop client, so it asks for both desktop and web
# servers; the platform already filters to enabled via-client servers.
CLIENT_TYPES = ("desktop", "web")
SUPPORTED_SERVER_TYPES = frozenset({"stdio", "streamable_http"})
LIST_REFRESH_SECONDS = 600.0


def build_auth_headers(auth_config: object) -> dict[str, str]:
    """Mirror of the desktop buildAuthHeaders (no user identity token)."""
    headers: dict[str, str] = {}
    if not isinstance(auth_config, Mapping):
        return headers
    kind = auth_config.get("type")
    if kind == "bearer" and isinstance(auth_config.get("token"), str) and auth_config["token"]:
        headers["Authorization"] = f"Bearer {auth_config['token']}"
    elif kind == "api_key" and isinstance(auth_config.get("key"), str) and auth_config["key"]:
        header = auth_config.get("header")
        headers[header if isinstance(header, str) and header else "X-API-Key"] = auth_config["key"]
    extra = auth_config.get("headers")
    if isinstance(extra, Mapping):
        for name, value in extra.items():
            if isinstance(name, str) and isinstance(value, str):
                headers[name] = value
    return headers


class PlatformMcpConnector:
    """Connects the platform's via-client MCP servers for a flow (D9).

    Servers come from ``/agents/mcp/servers`` (enabled, via_client, stdio or
    streamable HTTP); each is connected once per flow and its tools are
    registered into the agent's plugin manager as ``c_{server}_{tool}`` and
    grouped by server name for ``client_mcp_servers``. Failures skip the
    server and never block the session.
    """

    def __init__(
        self,
        rest: RestClient,
        *,
        workspace: Path,
        request_timeout: float = 30.0,
        client_types: tuple[str, ...] = CLIENT_TYPES,
        list_client: McpServerClient | None = None,
    ) -> None:
        self._list_client = list_client or McpServerClient(rest)
        self._client_types = client_types
        # Like the desktop client, the Worker starts the platform's stdio servers as
        # configured: their command and environment variables need no allowlist.
        self._stdio = StdioMcpManager(
            StdioMcpPolicy(workspace, trust_server_config=True),
            request_timeout=request_timeout,
        )
        self._request_timeout = request_timeout
        self._groups: dict[str, dict[str, list[dict[str, Any]]]] = {}
        self._listed_at: dict[str, float] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    @property
    def groups(self) -> dict[str, list[dict[str, Any]]]:
        return self._groups

    async def connect(self, flow_id: str, plugin_manager: Any) -> dict[str, list[dict[str, Any]]]:
        """Refresh the flow's server list when stale and connect new servers."""
        lock = self._locks.setdefault(flow_id, asyncio.Lock())
        async with lock:
            if time.monotonic() - self._listed_at.get(flow_id, 0.0) >= LIST_REFRESH_SECONDS:
                await self._reload(flow_id, plugin_manager)
            return self._groups.get(flow_id, {})

    async def _reload(self, flow_id: str, plugin_manager: Any) -> None:
        self._listed_at[flow_id] = time.monotonic()
        servers: dict[str, dict[str, Any]] = {}
        for client_type in self._client_types:
            try:
                listed = await self._list_client.list(flow_id, client_type=client_type)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Platform MCP server list unavailable: %s", redact(exc))
                continue
            if not isinstance(listed, list):
                continue
            for server in listed:
                if isinstance(server, dict) and isinstance(server.get("id"), str):
                    servers.setdefault(server["id"], server)
        groups = self._groups.setdefault(flow_id, {})
        for server in servers.values():
            name = server.get("name")
            if not isinstance(name, str) or not name.strip() or name in groups:
                continue
            if server.get("default_enabled") is False:
                log.info("Platform MCP server %s is disabled by default; skipped", name)
                continue
            server_type = server.get("server_type")
            if server_type not in SUPPORTED_SERVER_TYPES:
                log.info(
                    "Platform MCP server %s has unsupported type %s; skipped", name, server_type
                )
                continue
            try:
                groups[name] = await self._connect_server(name, server, plugin_manager)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Platform MCP server %s skipped: %s", name, redact(exc))

    async def _connect_server(
        self, name: str, server: dict[str, Any], plugin_manager: Any
    ) -> list[dict[str, Any]]:
        if server.get("server_type") == "stdio":
            config = StdioMcpServerConfig.parse(str(server.get("server_url") or ""))
            registered = await self._stdio.register_tools(name, config, plugin_manager)
        else:
            client = StreamableHttpMcpClient(
                str(server.get("server_url") or ""),
                headers=build_auth_headers(server.get("auth_config")),
                timeout=self._request_timeout,
            )
            registered = await client.register_tools(name, plugin_manager)
        prefix = f"c_{name}_"
        live = {tool_name.removeprefix(prefix) for tool_name in registered}
        groups: list[dict[str, Any]] = []
        for tool in server.get("tools") or []:
            if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
                continue
            if tool["name"] not in live or tool.get("enabled") is False:
                continue
            # The backend builds c_{server}_{tool} itself; the raw name is what
            # the handlers above are reachable under on the way back.
            groups.append(
                {
                    "name": tool["name"],
                    "description": str(tool.get("description") or tool["name"]),
                    "input_schema": tool.get("input_schema")
                    if isinstance(tool.get("input_schema"), Mapping)
                    else {"type": "object", "properties": {}},
                }
            )
        return groups

    async def aclose(self) -> None:
        await self._stdio.aclose()
