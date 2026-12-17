# MCP 接入

MCP（Model Context Protocol）是一种用统一协议把外部工具暴露给模型的标准。SDK 内置两类 MCP 客户端：**Streamable HTTP**（连接远程 MCP 服务端）和 **stdio**（由 SDK 启动并管理一个本地 MCP 子进程）。两者都把服务端的工具注册为 SDK 工具，注册后的工具与内置工具、自定义工具共用同一条权限、Hook、并发、取消与 REST 结果回报链。

适用场景：业务能力已经以 MCP 服务的形式存在（内部 API 网关、数据库查询、浏览器自动化等），不希望为每个能力重写一个 Python 工具函数。如果你能直接用 Python 写出工具，优先使用[自定义工具](hooks.md#注册自定义工具)，链路更短，也不引入额外的进程或网络依赖。

需要先了解一个事实：SDK 不实现 MCP 服务端，也不负责平台侧的 MCP 配置；它只负责「客户端连接 + 把工具调用接进统一调度链」。真实 MCP 服务端的兼容性目前只经过离线假服务端测试，接入前请使用方自行联调。

## 两种传输形态

```mermaid
flowchart LR
    subgraph local["你的进程"]
        H["StreamableHttpMcpClient"]
        M["StdioMcpManager"]
        C1["StdioMcpClient 子进程"]
        PM["PluginManager 以 c_ 前缀名称注册处理函数"]
        TD["ToolDispatcher 权限 Hook 执行 回报"]
    end
    S1["远程 MCP 服务端"]
    S2["本地 MCP 可执行程序"]
    TD --> PM
    PM --> H
    PM --> M
    M --> C1
    H -->|"HTTP POST，JSON 或 SSE 响应"| S1
    C1 -->|"stdin 换行分隔 JSON-RPC"| S2
    S2 -->|"stdout 响应帧"| C1
```

| 形态 | 入口 | 连接对象 | 何时使用 |
|------|------|----------|----------|
| Streamable HTTP | `StreamableHttpMcpClient` | 远程 HTTP/HTTPS 端点 | MCP 服务端已独立部署，或需要跨机器共享 |
| stdio | `StdioMcpManager` + `StdioMcpServerConfig` | SDK 启动的本地子进程 | MCP 服务以命令行程序形式分发（常见于社区 MCP server） |

Python SDK 不支持旧式的 SSE 传输型 MCP 服务端（握手到独立 SSE 端点、再经 POST 回传的那一类），只支持上述两类；SSE 型生态已普遍迁移到 Streamable HTTP。注意这与「Streamable HTTP 客户端可以接收 SSE 格式的响应帧」是两回事，后者是支持的。

## 注册后的工具如何被调用

`register_tools(...)` 做三件事：向服务端请求 `tools/list`，为每个工具生成名称 `c_{server}_{tool}`，把处理函数注册进 `PluginManager`。例如 `register_tools("business", ...)` 注册的服务端工具 `lookup` 在 SDK 内叫 `c_business_lookup`。同名注册会直接覆盖先前的处理函数。

### 权限：默认策略下不需要审批

`c_*` 工具名不在写操作黑名单中，因此各策略下的结论是：

| 场景 | 结果 |
|------|------|
| 默认 `CONFIRM` 策略 | 直接放行，不进入 ASK |
| `AUTO` 策略 | 直接放行 |
| `READONLY` 策略 | 拒绝（不在只读白名单内），除非为该工具名配置显式 `allow` 规则 |
| `ask` / `plan` 请求模式 | 不过滤，可被调用 |

SDK 无法判断一个远端 MCP 工具是否有副作用，所以「默认放行」意味着你需要自行决定哪些 MCP 工具应当逐次确认。做法是为具体工具名配置规则（见[细粒度配置](hooks.md#细粒度配置-permissionsettings)）：

```python
from taiyiagent import (
    PermissionPolicy,
    PermissionRule,
    PermissionRuleAction,
    PermissionSettings,
    TaiyiAgent,
)

agent = TaiyiAgent(
    ...,
    permission_settings=PermissionSettings(
        policy=PermissionPolicy.CONFIRM,
        rules=[
            PermissionRule(PermissionRuleAction.ASK, tool_name="c_business_send_mail"),
            PermissionRule(PermissionRuleAction.DENY, tool_name="c_business_drop_table"),
        ],
    ),
)
```

### 工具目录与能力快照

`register_tools` 只注册处理函数，不生成工具定义，因此 MCP 工具**不会**出现在 SDK 自动装配的本地工具目录（请求的 `available_tools` 与 `client_mcp_servers`）中。模型能否看到这些工具，取决于平台侧的 MCP 配置以及请求中显式列出的工具名。

平台下发 `mcp_tool` 事件后，SDK 在调度前会按本次请求的工具快照校验工具名：裸名 `c_{server}_{tool}` 或客户端形式 `c_local_c_{server}_{tool}` 任一出现在快照中即可通过，否则调用以 `Tool is not present in the capability snapshot` 失败。如果由调用方在 `ChatRequest.available_tools` 中显式列出，需要使用 `c_local_` 前缀形式；直接写裸名时，该名称因在本地已有处理函数而没有定义，会在装配阶段被丢弃。

## Streamable HTTP MCP

```python
import asyncio
import os

from taiyiagent import StreamableHttpMcpClient, TaiyiAgent


async def main() -> None:
    token = os.environ.get("TAIYIFLOW_MCP_TOKEN", "")
    client = StreamableHttpMcpClient(
        os.environ["TAIYIFLOW_MCP_URL"],
        headers={"Authorization": f"Bearer {token}"} if token else None,
    )
    async with TaiyiAgent(
        base_url=os.environ["TAIYIFLOW_BASE_URL"],
        api_key=os.environ["TAIYIFLOW_API_KEY"],
        flow_id=os.environ["TAIYIFLOW_FLOW_ID"],
        enable_builtin_tools=False,
    ) as agent:
        names = await client.register_tools(
            os.environ.get("TAIYIFLOW_MCP_NAME", "mcp"), agent.plugins
        )
        print("已注册的 MCP 工具：", ", ".join(names) or "无")

        session = agent.session()
        async for event in session.chat("查询今天的待办并发送摘要"):
            if event.message_text is not None:
                print(event.message_text, end="", flush=True)
        print()


asyncio.run(main())
```

`register_tools` 会把客户端登记为可关闭资源，`agent.aclose()` 时随 `agent.plugins` 一并关闭；不需要 Agent 时也可直接 `await client.aclose()`。`examples/mcp_http.py` 是同一示例的可运行版本。

### 构造参数

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `server_url` | `str` | 必填 | 只接受 `http`/`https`，否则抛 `ConfigurationError` |
| `headers` | `Mapping[str, str]` | 无 | 每个请求都携带的附加头，通常用于鉴权 |
| `timeout` | `float` | `30.0` | 单次 HTTP 请求的连接与读取超时（秒），必须为正 |
| `max_response_bytes` | `int` | `1,048,576` | 单次响应体上限，超出抛 `McpError` |
| `client` | `httpx.AsyncClient` | 内部创建 | 复用调用方的 HTTP 客户端；传入后由调用方负责关闭 |

### 一次 tools/call 的时序

```mermaid
sequenceDiagram
    participant D as ToolDispatcher
    participant C as StreamableHttpMcpClient
    participant S as MCP 服务端
    D->>D: 能力快照校验与权限检查
    D->>C: call_tool(工具名, 参数)
    C->>S: POST initialize（仅首次）
    S-->>C: 结果，可带 Mcp-Session-Id
    C->>S: POST notifications/initialized
    C->>S: POST tools/call（携带 Mcp-Session-Id）
    S-->>C: JSON 或 SSE 响应
    C-->>D: result 对象，包装为 ToolResult
    D->>D: 经 REST 回报平台
```

细节：

- **协议版本**：`initialize` 使用协议版本 `2025-03-26`，客户端信息为 `taiyiflow-pythonsdk`。初始化由锁保护，并发调用只初始化一次。
- **请求头**：`Accept` 同时带 `application/json` 与 `text/event-stream`；服务端在任意响应中返回 `Mcp-Session-Id` 时，后续请求都会回带该头。
- **响应格式**：按 `Content-Type` 区分。JSON 直接解析；SSE 则在所有事件中查找 `id` 等于本次请求 id 的那条，进度通知等其他事件被忽略。响应 `id` 不匹配、JSON-RPC `error`、非 2xx 状态码、非法 JSON 都抛 `McpError`。
- **不跟随重定向**：内部客户端 `follow_redirects=False`，3xx 按 HTTP 错误处理。
- **会话结束**：`aclose()` 时若已初始化且持有会话 id，会向服务端发 `DELETE` 终止会话；失败只记警告。
- **取消与超时不重放**：调用被取消或超时时，请求直接中止，SDK 不会自动重新发送 `tools/call`。远端工具可能已经执行，是否重试由你的业务决定。
- **结果原样透传**：服务端返回的 `result` 对象（通常是 `content` 数组）作为工具结果载荷原样交给回报链，SDK 不解析其中的文本或资源块。

## stdio MCP

```python
import asyncio
import os
from pathlib import Path

from taiyiagent import StdioMcpManager, StdioMcpPolicy, StdioMcpServerConfig, TaiyiAgent


async def main() -> None:
    workspace = Path("./workspace").resolve()
    policy = StdioMcpPolicy(
        workspace=workspace,
        allowed_commands=frozenset({"my-mcp-server"}),
        allowed_environment=frozenset({"MCP_MODE"}),
    )
    manager = StdioMcpManager(policy)
    config = StdioMcpServerConfig(
        command="my-mcp-server",
        args=("--readonly",),
        env={"MCP_MODE": "safe"},
    )
    async with TaiyiAgent(
        base_url=os.environ["TAIYIFLOW_BASE_URL"],
        api_key=os.environ["TAIYIFLOW_API_KEY"],
        flow_id=os.environ["TAIYIFLOW_FLOW_ID"],
        workspace=workspace,
        enable_builtin_tools=False,
    ) as agent:
        names = await manager.register_tools("local", config, agent.plugins)
        print("已注册的 stdio MCP 工具：", ", ".join(names) or "无")

        session = agent.session()
        async for event in session.chat("你好"):
            if event.message_text is not None:
                print(event.message_text, end="", flush=True)
        print()


asyncio.run(main())
```

`StdioMcpManager` 以配置的内容哈希为键复用子进程：相同配置多次注册或调用共享同一个进程，不同配置各起一个。`register_tools` 会把管理器登记为可关闭资源，Agent 关闭时全部子进程一并结束。

### 为什么默认全部拒绝

stdio 形态会在你的机器上启动一个可执行程序，并把模型生成的参数交给它。SDK 无法审查这个程序做什么，因此策略采用白名单：命令、显式环境变量都必须逐项放行。这与[Shell 工具](plugins.md#shell-与后台进程)的白名单思路一致。

### 默认拒绝项与限制

- **命令默认全部拒绝**：`command` 必须精确出现在 `allowed_commands` 中。
- **显式环境变量默认全部拒绝**：`env` 中的每个键都必须在 `allowed_environment` 中。
- **配置来自可信来源时可免白名单**：`trust_server_config=True` 表示服务配置来自应用信任的来源，命令与环境变量不再逐项放行；其余限制照常生效。Worker 自动装配平台 MCP 服务时使用这一方式，与桌面端按平台配置原样启动一致。
- **不经过 shell**：命令与参数直接交给 `create_subprocess_exec`，不解释引号、转义、管道或重定向。
- **环境变量最小化**：子进程只继承 `HOME`、`LOGNAME`、`PATH`、`SHELL`、`TERM`、`USER`（存在时）与已放行的显式变量，其余一律不传。
- **工作目录限定在 workspace 内**：`cwd` 未指定时为 policy 的 `workspace`；指定时必须解析到 workspace 之内的已存在目录。这是应用层路径约束，不是操作系统沙盒，已放行的程序仍拥有当前系统用户的全部权限。
- **敏感值不落日志**：`StdioMcpServerConfig` 的 `repr` 只显示参数与变量的数量，不输出内容；配置不写入任何持久化存储。子进程的 stderr 只保留末尾 65,536 字节用于诊断，不写日志。
- **上限**：见下表。

| `StdioMcpPolicy` 字段 | 默认值 | 含义 |
|------------------------|--------|------|
| `workspace` | 必填 | 工作目录约束的根 |
| `allowed_commands` | 空 | 允许启动的命令名 |
| `allowed_environment` | 空 | 允许传入的环境变量名 |
| `trust_server_config` | `False` | 服务配置来自可信来源，命令与环境变量免白名单 |
| `inherited_environment` | `HOME`、`LOGNAME`、`PATH`、`SHELL`、`TERM`、`USER` | 从当前进程继承的变量名 |
| `max_servers` | `16` | 管理器同时持有的子进程数 |
| `max_arguments` | `64` | 参数个数上限 |
| `max_argument_chars` | `16,384` | 单个参数长度上限 |
| `max_frame_bytes` | `1,048,576` | 单个 stdout 协议帧上限，超出即断开 |
| `output_tail_bytes` | `65,536` | stderr 保留长度 |
| `max_lifetime` | `1800.0` | 子进程最长运行秒数，到期后关闭 |
| `stop_timeout` | `2.0` | 关闭时先 `terminate`，超时后 `kill` |

`StdioMcpManager(policy, request_timeout=30.0)` 的 `request_timeout` 是单次请求等待响应的秒数。

### 子进程的生命周期

子进程在首次 `list_tools` 或 `call_tool` 时才启动，启动前先执行策略校验，初始化握手失败会立即关闭进程并抛错。请求以换行分隔的 JSON-RPC 写入 stdin，响应按 `id` 从 stdout 分发；stdout 也接受 `Content-Length` 头分帧。

- 请求超时抛 `McpError`，对应的迟到响应会被丢弃，进程保持运行。
- 进程退出、输出非法帧或帧超限时，所有挂起请求以错误结束；管理器会移除该实例，下一次调用重新启动。
- 运行满 `max_lifetime` 后进程被关闭，挂起请求失败，后续调用重新启动。
- 写入阶段被取消或写入失败时，客户端关闭进程并向上传播错误；等待响应期间被取消只丢弃该请求，进程保持运行。两种情况都不会重放请求。

### StdioMcpServerConfig

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `command` | `str` | 必填 | 可执行程序名 |
| `args` | `tuple[str, ...]` | `()` | 参数，逐项传递 |
| `env` | `Mapping[str, str]` | 空 | 显式环境变量 |
| `cwd` | `Path \| None` | `None` | 工作目录，缺省为 workspace |

除直接构造外，`StdioMcpServerConfig.parse(value, environment)` 可从字符串解析：`stdio://<命令> [参数...]`（按空白切分，不做引号处理）或 `data:` 开头、内容为 JSON 对象的 URI（支持 base64）。`from_dict(mapping)` 接受含 `command`/`args`/`env`/`cwd` 的字典。这两种形式用于把平台 MCP 配置中的 stdio 描述转换为本地配置。

## 平台 MCP 配置管理

`agent.mcp_servers`（`McpServerClient`，路径 `/api/v1/agents/mcp/servers`）用于管理平台侧的 MCP server 配置：

| 方法 | 说明 |
|------|------|
| `await list(flow_id, client_type="web")` | 列出某个 Flow 可用的 server 配置，返回平台原始 JSON |
| `await create(server)` / `await update(server_id, server)` | 新建或更新配置，字段以后端 schema 为准 |
| `await set_enabled(server_id, enabled)` | 启用或停用 |
| `await delete(server_id)` | 删除配置 |

```python
servers = await agent.mcp_servers.list(flow_id)
await agent.mcp_servers.set_enabled(server_id, False)
```

平台配置只决定模型侧可用的来源，不会改变 SDK 的本地权限链，也不会自动扩大请求的工具集合。平台经 `mcp_tool` 事件下发到客户端的调用，只有名称通过能力快照校验且匹配到本地已注册的处理函数时才由 SDK 执行。

Python SDK 不提供让模型在运行时增删改 MCP 配置的工具（桌面端有这一组管理工具）。配置权在部署者：`TaiyiAgent` 构造参数、Worker YAML 或上面的编程接口。动态增删涉及配置持久化与多实例一致性，不属于 SDK 的职责范围。SDK 也不做基于系统负载的工具节流，只有并发上限控制。

## 数字员工子任务的 MCP resolver

`run_subtask` 派发子任务时，父请求只把 MCP server 的**名称**写入能力快照，不传递含凭证的配置。Worker 执行对话型子任务时，若快照带有 server 名称，必须配置 `extensions.subtask-mcp-resolver`，否则任务以配置错误失败：

```python
from collections.abc import Mapping


class McpResolver:
    def resolve(self, flow_id: str, server_names: frozenset[str]) -> Mapping[str, dict]:
        # 只返回快照允许的名称；凭证在此时读取，不进入能力快照
        return {
            name: {"command": "my-mcp-server", "args": ("--readonly",)}
            for name in server_names
            if name == "local"
        }
```

```yaml
extensions:
  subtask-mcp-resolver: your_package.mcp:McpResolver
```

`resolve(flow_id, server_names)` 可以是同步或异步方法，返回「server 名称 → 配置对象」映射。SDK 只保留名称在允许集合内、值为映射的条目，写入子请求的 `client_mcp_servers`。未配置 resolver 而快照又带有 server 名称时，任务在发起流之前失败。这条链路只有离线测试覆盖。

## 常见误区

- **注册了工具，模型却看不到**：`register_tools` 不生成工具定义，不会进入自动装配的本地工具目录。请检查平台侧 MCP 配置或请求中显式列出的工具名（见上文「工具目录与能力快照」）。
- **以为 MCP 工具会弹审批**：默认 `CONFIRM` 策略对 `c_*` 工具直接放行；有副作用的工具请配置 `ask` 规则。
- **`READONLY` 下 MCP 工具全部被拒**：这是有意的 fail-closed 设计，需要时为具体工具名配置 `allow` 规则。
- **把 stdio 的 workspace 约束当成沙盒**：它只约束工作目录，不限制程序的系统权限。
- **超时后以为远端没有执行**：SDK 不重放请求，但服务端可能已经完成调用；重试前请确认工具是否幂等。
- **同一个 HTTP 客户端传给多个 Agent**：客户端被登记为可关闭资源，先关闭的 Agent 会关闭连接，影响其他使用者。每个 Agent 使用独立的客户端，或自行管理生命周期。
