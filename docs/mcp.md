# MCP 接入

SDK 支持 Streamable HTTP 与 stdio 两种 MCP 形态。注册后的工具以 `c_{server}_{tool}` 命名，与内置和自定义工具共用权限、Hook、并发、取消和 REST 结果回报链。

## Streamable HTTP MCP

```python
from taiyiagent import StreamableHttpMcpClient

client = StreamableHttpMcpClient(
    "https://mcp.example.com/mcp",
    headers={"Authorization": "Bearer ..."},
)
names = await client.register_tools("business", agent.plugins)
```

- `server_url` 只接受 HTTP/HTTPS。
- 支持 JSON 与 SSE 响应、MCP session header 和响应大小上限。
- 注册到 `agent.plugins` 后，客户端由插件管理器统一关闭。
- 取消和超时不会隐式重放 `tools/call`。

真实服务端兼容性仍需使用方联调。

## stdio MCP

```python
from pathlib import Path
from taiyiagent import StdioMcpManager, StdioMcpPolicy, StdioMcpServerConfig

policy = StdioMcpPolicy(
    workspace=Path("./workspace"),
    allowed_commands=frozenset({"my-mcp-server"}),
    allowed_environment=frozenset({"MCP_MODE"}),
)
manager = StdioMcpManager(policy)
config = StdioMcpServerConfig(
    command="my-mcp-server",
    args=("--readonly",),
    env={"MCP_MODE": "safe"},
    cwd=Path("./workspace"),
)
names = await manager.register_tools("local", config, agent.plugins)
```

### 默认拒绝项

- 命令默认全部拒绝，必须加入 `allowed_commands`。
- 显式环境变量默认全部拒绝，必须加入 `allowed_environment`。
- 配置解析不经过 shell，不解释 shell 引号、转义、管道或重定向。
- cwd 必须位于 workspace；该限制仍不是操作系统沙盒。
- server 数、参数、帧、输出和进程寿命均有上限。

敏感 env 不持久化、不写日志。stdio 子进程由 SDK 管理，关闭与取消按资源所有权清理。

## 平台 MCP 配置

`agent.mcp_servers` 提供平台 MCP server 配置管理。平台配置只决定可用来源，不会绕过本地权限链或自动扩大请求工具集合。

Worker 子任务的 MCP resolver 只能解析能力快照允许的 server 名称；敏感配置只用于本次请求，不进入能力快照。

## 与桌面端的范围边界（Phase 18 定案口径）

以下 Electron 能力经评估**刻意不纳入** Python SDK（2026-12-02 决策 Q20=B）：

- **legacy SSE 型 MCP server**（Electron `server_type: sse`）：Python 仅支持 Streamable HTTP 与 stdio 两类。SSE 型生态已迁移 Streamable HTTP；使用方有存量 SSE 服务时再立项补齐。注意 Streamable HTTP 客户端本身支持 SSE 格式的响应帧（见上文），这与 legacy SSE 传输型是两回事。
- **运行时 MCP 管理工具 7 件套**（`mcp_list_servers`/`mcp_list_tools`/`mcp_toggle_server`/`mcp_toggle_tool`/`mcp_add_server`/`mcp_edit_server`/`mcp_delete_server`）：Python 的 MCP 配置权在部署者（`TaiyiAgent` 构造参数 / Worker YAML / `agent.mcp_servers` 编程式管理），不提供模型可操作的运行时 CRUD 工具面——动态增删涉及配置持久化与多实例一致性，超出 SDK 边界。

同理，负载感知节流（Electron tool-throttle + system-load-monitor，决策 Q21=B）暂缓：Python 仅有并发上限控制，Worker 长驻场景出现实际资源争抢时再评估。
