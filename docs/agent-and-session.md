# 智能体与会话

`TaiyiAgent` 是 SDK 的主入口：一个实例绑定一个平台 Flow，持有连接、凭证、工具与权限配置，并负责所有会话的生命周期。`AgentSession` 表示一个独立的对话会话，提供流式对话、执行控制与审批裁决。SDK 只提供 `asyncio` 原生 API，不维护隐式创建事件循环的同步镜像。

适用场景：后台服务或 CLI 需要用 Python 驱动平台上的智能体，流式读取回答，让模型调用本地工具（文件、搜索、Shell、自定义工具），并在断线、暂停或工具结果未送达时以可对账的方式恢复。如果你的需求是常驻接单的「数字员工」，请直接看[数字员工](digital-worker.md)；本页讲的是主动调用型的 Agent/Session API。

## 概念模型

```mermaid
flowchart LR
    A["TaiyiAgent<br/>一个实例 = 一个 Flow"] --> S1["AgentSession<br/>独立会话与状态机"]
    A --> S2["AgentSession<br/>..."]
    S1 --> Q["有界事件队列<br/>容量 event_queue_size"]
    S1 --> R["RunContext<br/>run_id / checkpoint / 输入模板"]
    S1 --> P["审批等待<br/>approve / deny"]
    Q --> C["调用方<br/>async for event in stream"]
    S1 -->|"首帧请求"| T["平台<br/>WS 或 SSE"]
    T -->|"message / client_tool / close"| Q
    S1 -->|"工具结果 REST 回报"| T
```

| 对象 | 作用 | 关键事实 |
|------|------|----------|
| `TaiyiAgent` | 配置与资源所有者 | 绑定一个 Flow；`session()` 创建会话；`aclose()` 中断全部会话并关闭插件与 HTTP 客户端 |
| `AgentSession` | 一个会话的状态机 | 持有 `session_id`、`state`、`run_context`、事件队列与审批登记；同一时刻只承载一个活跃 run |
| run | 平台上的一次执行 | 由 `run_id` 标识。`chat()`/`retry()`/`repeat()` 创建新 run；`attach()`/`resume()` 只是重新接回已有 run |
| 事件流 `SessionStream` | 单一异步迭代器 | 由会话的后台生产任务填充；Hook 只是观察者，不与 `async for` 竞争消费 |
| 检查点 checkpoint | 平台持久化的可续跑点 | 由平台在暂停、工具挂起、网络冻结时创建；`resume(checkpoint)` 从它续跑而不重发输入 |
| `RunContext` | 会话内的运行上下文 | 记录 `run_id`、`checkpoint_id`、最近一次输入与请求选项快照，供恢复与 retry/repeat 复用 |

理解这些对象的关系后，下面两件事最容易被误解，先说明：

- **会话状态由 SDK 与平台共同决定**。本地 `session.state` 是 SDK 对「本地连接 + 平台已确认事实」的综合判断；流结束不等于执行完成（见[会话状态](#会话状态)）。
- **工具在你的进程里执行，结果经 REST 回报平台**。模型决定调用什么工具，SDK 负责权限检查、执行、回报；回报失败不会重跑工具，而是进入 Outbox 补传（见[执行控制与恢复](execution-control.md#工具结果-outbox)）。

## 创建 TaiyiAgent

```python
import asyncio
import os

from taiyiagent import TaiyiAgent


async def main() -> None:
    async with TaiyiAgent(
        base_url=os.environ["TAIYIFLOW_BASE_URL"],
        api_key=os.environ["TAIYIFLOW_API_KEY"],
        flow_id=os.environ.get("TAIYIFLOW_FLOW_ID"),  # 省略时用服务端默认 Flow
    ) as agent:
        session = agent.session()
        async for event in session.chat("用三句话介绍这个 Flow 能做什么"):
            if event.message_text is not None:
                print(event.message_text, end="", flush=True)
        print()


asyncio.run(main())
```

推荐使用 `async with TaiyiAgent(...)`。手动创建时必须在最后调用 `await agent.aclose()`，否则在途会话、工具子进程与 HTTP 连接不会被清理。`aclose()` 的顺序是：中断全部已登记会话 → 取消后台的检查点补传任务 → 关闭插件 → 关闭 REST 客户端。重复调用是幂等的；关闭后再调用 `agent.session()` 抛 `ConfigurationError`。

### 连接与身份

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `base_url` | `str` | 必填 | 平台地址，末尾 `/` 会被去掉 |
| `api_key` | `str \| None` | 无 | 静态 API Key；与 `access_token` 至少提供一个 |
| `access_token` | `Callable[[], str] \| None` | 无 | 动态令牌函数，每次 REST 请求、每次 WS 握手都重新读取最新值；提供时优先于 `api_key` |
| `credential_headers` | `Mapping[str, str] \| None` | 空 | 附加到每个请求与 WS 握手的凭证头 |
| `flow_id` | `str \| None` | 服务端默认 Flow | 显式值优先；省略时在首次执行前异步读取 `/api/v1/config` 的 `default_flow_id`。空白字符串直接抛 `ConfigurationError` |
| `client_id` | `str \| None` | 本地持久化标识 | 客户端标识，写入首帧与执行控制请求 |
| `device_id` | `str \| None` | 回退为 `client_id` | 设备标识 |
| `identity_path` | `str \| Path \| None` | `~/.taiyiflow/client-id` | 自定义客户端标识文件；首次运行自动生成 UUID 并以 `0600` 权限写入 |
| `client_type` | `str` | `"device"` | 首帧客户端类型：`web`、`device`、`cli` 或 `desktop`。服务端按该值合并内置技能：`web`/`desktop` 合并完整领域技能集，`cli` 合并 echarts/mermaid，`device` 只有所有客户端共有的基础列表（后端没有 `device` 专属技能键）。请求里显式给出的 `client_type` 优先于该值 |
| `timeout` | `float` | 30 秒 | REST 请求超时 |
| `connect_timeout` | `float` | 10 秒 | WebSocket 握手超时 |
| `http_client` | `httpx.AsyncClient \| None` | 自建 | 复用调用方的 HTTP 客户端；此时 `aclose()` 不会关闭它 |
| `on_unauthorized` | 回调 | 无 | REST 收到 401 或网关登录页时触发一次，回调应刷新 `access_token` 的来源；刷新后最多重试一次 |
| `service_base_url` / `external_base_url` / `external_credential` | 见[传输协议参考](protocol.md#回填、查询与投票) | 自动推导 | 服务通道与外部回填通道的基址与凭证，仅网关双路由部署需要显式配置 |

### 会话与流

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `max_sessions` | `int` | 100 | 同时登记在 Agent 上的会话上限；会话落终态或进入 `PAUSED`/`SUSPENDED`/`DISCONNECTED` 后从登记表移除并释放名额 |
| `max_session_concurrency` | `int \| None` | 无（用服务端配额） | 显式并发执行上限，`>= 0`；`0` 阻止新对话。未设置时消费 `/api/v1/config` 的 `client_max_session_concurrency`（缺省 3，负值视为不限） |
| `event_queue_size` | `int` | 256 | 单会话有界事件队列容量，必须为正 |
| `stream_protocol` | `StreamProtocol \| str` | `AUTO` | `AUTO`、`SSE` 或 `WEBSOCKET` |
| `stream_idle_timeout` | `float` | 1200 秒 | 流空闲看门狗；0 关闭空闲检查 |
| `tool_execution_timeout` | `float \| None` | 自动推导 | 工具执行期；仅在大于推导值时生效 |
| `recovery_policy` 等恢复参数 | 见[断线恢复与 Outbox](#断线恢复与-outbox) | | |

**协议选择**：`AUTO` 读取服务端 `/api/v1/config` 的 `stream_protocol`，解析结果缓存在 Agent 内；读取失败或值未知时回落 WebSocket。AUTO 模式下 WebSocket **建连失败**会回退到 SSE；回退只发生在流尚未建立时，已建立的执行不会在活跃流中切换协议并重复启动。显式配置 `SSE` 或 `WEBSOCKET` 时不读取服务端配置，也不回退。

**流空闲看门狗**：每个流建立时启动一个超时计时，默认 1200 秒内没有任何入站事件（含心跳）即视为空闲超时。工具事件到达后，计时切换为工具执行期，派发结束后切回空闲期。工具执行期按 `max(31 分钟, 已注册工具最大时长 + 60 秒)` 推导；`register_tool(..., max_execution_time=...)` 用于声明自定义工具时长，媒体理解工具默认文档/图片 29 分钟、音视频 59 分钟，`run_subtask` 默认 1 小时。超时后：`MANUAL` 恢复策略下会话置 `ERROR`，`AUTO` 走正常恢复链路。

**会话并发守卫**：只在新执行入口 `chat()` 计数处于执行态的会话（`CONNECTING`/`STREAMING`/`TOOL_CALLING`/`PAUSING`/`PAUSED`/`RESUMING`/`RESTARTING`），达到上限抛 `SessionConflictError`（`Maximum concurrent executing sessions reached: N`）。`resume()`/`attach()`/`retry()`/`repeat()` 与自动恢复不计入。上限取显式 `max_session_concurrency`，否则取已缓存的 `/api/v1/config` 配额。`chat()` 是同步方法，不能为了拉取配置而阻塞，因此冷启动（配置尚未解析）的第一个会话先放行；配置解析后，从第二个并发会话起在流建立前复核（拉取失败回落为不限）。这是相对 Java SDK 阻塞式入口的文档化偏差。另外，同一工作区被多个执行态会话占用时只打印一条非阻断 WARN，不阻止执行——并行会话写同一目录可能互相覆盖文件。

**`/api/v1/config` 缓存**：成功结果永久缓存；失败进入约 30 秒的负缓存，期间重复请求直接抛出同一异常，之后重试。`await agent.get_service_config(refresh=True)` 强制刷新。常用访问器：

| 访问器 | 返回 |
|--------|------|
| `client_max_session_concurrency()` | 缺失或非法时为 3；显式 `0` 与负值原样返回 |
| `max_parallelism_subtask()` | 缺失或非法为 `None`；`0` 表示禁用 `run_subtask`；其余上限 32 |
| `agent_auto_loop_max_rounds()` | 非负整数，`0` 是有效值 |
| `max_input_tokens()` | 正整数；服务端权威，仅作访问器不下发 |
| `support_suspend()` | 仅当 `feature_flags.support_suspend` 为 `true` 时为 `True` |
| `license()` | `LicenseSummary \| None`，授权摘要，见[执行控制与恢复](execution-control.md#授权摘要预检) |

### 权限与工具

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `permission_policy` | `PermissionPolicy \| str` | `CONFIRM` | `AUTO`、`CONFIRM` 或 `READONLY` |
| `permission_settings` | `PermissionSettings \| None` | 无 | 细粒度规则、写确认、浏览器模式、类别策略；未传时按 `permission_policy` 生成 |
| `permission_hook` | `PermissionHook \| None` | 无 | 替换默认策略入口的策略级 Hook |
| `permission_hooks` | `list[PermissionHook]` | 空 | 默认策略之后追加的权限 Hook |
| `permission_timeout` | `float` | 300 秒 | 本地 ASK 等待超时，必须非负；0 表示永不超时 |
| `workspace` | `str \| Path \| None` | 当前目录 | File/Search/Shell 与受控子进程的工作区根目录 |
| `allowed_shell_commands` | 序列 | 空 | Shell 可执行命令白名单，默认拒绝一切命令 |
| `shell_command_timeout` | `float` | 30 秒 | 前台 Shell 命令超时，必须为正 |
| `enable_builtin_tools` | `bool` | `True` | 注册内置 File/Search/Shell 等工具 |
| `enable_media_tools` | `bool \| None` | 跟随内置工具 | 独立控制媒体理解工具 |
| `enable_request_user_action` | `bool` | `False` | 注册 `request_user_action`，见[插件](plugins.md#request-user-action) |
| `tool_hooks` | `list[ToolExecutionHook]` | 空 | 全局工具 Hook |
| `skill_supplier` / `skill_manager` / `default_skill_names` | 见[技能](skills.md) | 无 / 无 / 空 | 技能供应与默认发送全文的技能 |
| `browser_settings` | `BrowserSettings \| None` | 禁用 | 可选 Chromium 配置，见[浏览器](browser.md) |

未显式传 `permission_hook` 时，内置 `PermissionGate` 作为默认策略入口；显式 `permission_hook` 完全替换 gate。`permission_hooks` 是在默认策略之后追加的观察者或裁决者。工具执行链、三档策略的差异与本地 ASK 的行为见 [Hook 与权限审批](hooks.md)。

自定义工具用 `agent.register_tool(name, handler, *, definition=None, max_execution_time=None)` 注册，返回 Agent 自身以便链式调用：

```python
from typing import Any

from taiyiagent import ToolExecutionContext, ToolResult


async def business_lookup(context: ToolExecutionContext, call) -> ToolResult:
    return ToolResult(tool_call_id=call.id, success=True, result={"session": context.session_id})


agent.register_tool("business_lookup", business_lookup, max_execution_time=120.0)
```

### 断线恢复与 Outbox

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `recovery_policy` | `RecoveryPolicy \| str` | `MANUAL` | `MANUAL` 或 `AUTO` |
| `recovery_max_attempts` | `int` | 2 | 自动恢复最大尝试次数，必须为正 |
| `recovery_min_backoff` | `float` | 0.5 秒 | 恢复退避下限 |
| `recovery_max_backoff` | `float` | 5 秒 | 恢复退避上限，不得小于下限 |
| `auto_restart_on_execution_loss` | `bool` | `True` | 仅在确认执行丢失且无副作用不确定时允许安全 start |
| `resume_establish_timeout` | `float` | 60 秒 | resume/attach 建流后等待首个流事件的超时，0 禁用；超时按可恢复错误退避 |
| `state_dir` | `str \| Path \| None` | 无 | 启用文件 Outbox（写入 `<state_dir>/report-outbox`）；与 `outbox` 互斥 |
| `outbox` | `InMemoryReportOutbox \| None` | 内存 Outbox | 注入自定义有界结果 Outbox |

恢复决策顺序、检查点与补传细节见 [执行控制与恢复](execution-control.md)。

### 请求默认值与项目指令

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `request_defaults` | `RequestDefaults` | `RequestDefaults()` | Agent 级首帧请求默认值，只填充请求中为空的字段 |
| `flow_adapter` | `Callable[[ChatRequest], ChatRequest \| None]` | `None`（关闭） | 新执行请求的定制回调，见下文 |
| `instruction_directories` | 目录序列 | 空（关闭） | 显式目录列表，启用后从目录加载项目指令文件 |
| `instruction_files` | 文件序列 | 空（关闭） | 逐个读取的指令文件（如工作区根的 `AGENTS.md`），排在 `instruction_directories` 的文件之前；只读给出的文件本身 |

`RequestDefaults` 覆盖 `request_type`、`input_type`/`output_type`（默认 `chat`）、`model`、`reasoning`、`internet_search`、`knowledge_scopes`/`knowledge_docs`、`auto_loop_enabled`（默认 `False`）、`auto_loop_max_rounds`、`image_generation`、`group_id`、`relation_sessions`、`agent_app_id`/`agent_app_owner_id`、`client_context_dir`、`long_term_memory_enabled`、`cross_session_memory_enabled`：

```python
from taiyiagent import ImageGeneration, RequestDefaults, TaiyiAgent

agent = TaiyiAgent(
    base_url="https://your-platform.example.com",
    api_key="your-api-key",
    flow_id="my-agent-flow",
    request_defaults=RequestDefaults(
        model="my-model",
        reasoning=True,
        image_generation=ImageGeneration.OFF,
        relation_sessions=["session-a", "session-b"],
    ),
    instruction_directories=["./project"],
)
```

- 默认值只填充 `None` 字段，调用方显式传入的值始终优先。
- `image_generation` 为 `AUTO` 时不发送字段（由服务端决定）；`ON`/`OFF` 发送显式布尔值。
- `relation_sessions` 在配置层校验：空白条目或去重后超过 5 个直接报错；请求层再做去空白、按序去重并截断到 5 个。
- `retry()`、`repeat()` 与执行丢失后的安全 restart 复用首轮请求的选项快照，之后修改默认值不会导致重发漂移；`attach()`/`resume()` 不重发请求选项。
- `auto_loop_enabled=True` 且未显式指定 `auto_loop_max_rounds` 时，首帧装配回落服务端 `/api/v1/config` 的 `agent_auto_loop_max_rounds`；配置不可用时保持未指定，不阻断对话。

### flow_adapter 请求定制

`flow_adapter` 是可选的同步回调 `Callable[[ChatRequest], ChatRequest | None]`，在每次**新执行**请求出站前调用：`chat()`、`retry()`、`repeat()` 与执行丢失后的安全 restart。`attach()`/`resume()` 的恢复请求不经过定制。

```python
from taiyiagent import ChatRequest


def adapter(request: ChatRequest) -> None:
    # 就地修改：此时 request_defaults 已应用，定制值优先于默认值
    request.group_id = "my-group"


agent = TaiyiAgent(..., flow_adapter=adapter)
```

- 调用时序：`request_defaults` 应用之后、客户端身份与 `execution_mode="start"` 装配之前；回调内看到的 `execution_mode` 尚未赋值。
- 返回 `None`（或无返回值）保留原请求，就地修改生效；返回 `ChatRequest` 则替换请求，其 `session_id` 会被重新固定为当前会话；返回其他类型抛 `ConfigurationError`。
- 回调异常直接向调用方传播，请求不会发出。回调应保持轻量同步，不做阻塞 IO。
- 定制只改首帧请求字段，不改变工具权限、审批与回报链。

`instruction_directories` 默认关闭，不扫描用户主目录。启用后按目录加载 `CLAUDE.md`、`AGENTS.md`、`.github/copilot-instructions.md` 及对应 `.local.md` 变体，以 `client_instructions` 随首帧发送：

- 单文件超过 256KB 跳过；合并内容预算 1MB（按字符计，不含合并头），超预算即停止加载剩余文件。
- 披露的 `filePath` 是相对配置目录的路径，不包含本机绝对路径。
- 调用方显式传入 `client_instructions` 时不覆盖；`attach()`/`resume()` 不加载。

每次新发起对话时，SDK 还会以 `tweaks.taiyiflow_environment` 随首帧发送「客户端环境」（操作系统、CPU 架构、会话工作目录、`执行目标: client`，以及进程内探测一次的 PATH 上的 node、python3、rg、uv 版本），格式与桌面端一致；`client_kind`（`assistant` / `agentbot` / `text`）给出时追加 `客户端类型` 一行，Worker 按凭证形态自动传入（主体凭证为 `assistant`，人类账号为 `text`，其余为 `agentbot`，可用 `collaboration_client_type` 覆盖）。调用方自带的同名键会被覆盖，`attach()`/`resume()` 不发送。

## 一次对话的内部时序

`session.chat()` 是同步方法，它只完成请求装配并返回 `SessionStream`；真正的连接、读取与状态迁移在一个后台生产任务里进行，调用方通过 `async for` 从队列取事件。

```mermaid
sequenceDiagram
    participant C as 调用方
    participant S as AgentSession
    participant P as 生产者任务
    participant T as 平台
    participant D as 工具派发任务
    C->>S: session.chat("...")
    S-->>C: SessionStream
    S->>P: 启动后台任务
    P->>T: 建立 WS 或 SSE，10 秒内发送首帧
    T-->>P: message / heartbeat / client_tool / close
    P->>S: 更新 RunContext，调用流 Hook
    P->>S: 事件放入有界队列
    S-->>C: async for 取出事件
    P->>D: 工具事件并发派发（不阻塞读流）
    D->>T: 权限检查、执行工具、REST 回报结果
    T-->>P: close
    S-->>C: StopAsyncIteration，状态落 DONE / PAUSED / SUSPENDED / DISCONNECTED
```

首帧请求由以下步骤装配：填入 `session_id` → 应用 `request_defaults` → 注入 `principal_id` 默认值（如配置了供应器）→ 调用 `flow_adapter` → 写入 `client_id`/`device_id`/`client_type` → 设 `execution_mode="start"` → 解析 Flow 并装配本地工具绑定（`available_tools` 与 `client_mcp_servers`）与技能包 → 加载项目指令 → 建立连接。首帧之后服务端不再读取对话 WebSocket，所有后续交互（工具结果、暂停、取消）都走 REST。

## AgentSession API

### 创建会话与对话

```python
session = agent.session()  # 本地生成随机 session_id
session = agent.session("session-1")  # 指定 session_id；重复登记同一 id 抛 SessionConflictError

stream = session.chat("生成摘要")
stream = session.chat(
    "总结附件",
    tweaks={"temperature": 0.2},
    input_files=["/server/upload/report.pdf"],
    request_type="agent",
)
async for event in stream:
    ...
```

`chat(message, *, tweaks=None, input_files=None, request_type=None)` 的 `message` 也可以是完整的 `ChatRequest`；此时不能再组合 `tweaks`、`input_files` 或 `request_type`，否则抛 `ValueError`。传入的 `ChatRequest` 会被深拷贝，`session_id` 固定为当前会话。

`chat()` 只允许在 `IDLE`/`DONE`/`CANCELLED`/`INTERRUPTED`/`ERROR`/`DISCONNECTED` 状态下调用；会话正在执行时再次调用抛 `SessionConflictError`。需要续接已有执行请用 `attach()`/`resume()`，需要重做请用 `retry()`/`repeat()`（见[执行控制与恢复](execution-control.md)）。

同一会话多轮 `chat()` 会复用 `session_id`，平台侧以此保留对话历史；`agent.session()` 新建的会话彼此隔离。

### 读取事件流

`StreamEvent` 只有两个字段：`event`（事件名字符串）与 `data`（负载）。常用判断属性：

| 属性 / 方法 | 含义 |
|-------------|------|
| `message_text` | `data.chunk` 为字符串时返回它，否则 `None`；只应从这里提取回答文本 |
| `is_message` / `is_heartbeat` / `is_error` / `is_close` | 事件类型判断 |
| `is_split_assistant_message` | `message` 事件且 `data.split_assistant_message == true`：上一条 AI 消息到此结束，后续 chunk 属于新消息；该事件本身不带文本 |
| `is_tool` | `tool_call`、`client_tool`、`mcp_tool`、`built_in` 四类之一 |
| `error_message` / `error_type` | `error` 事件的 `data.error` 与 `data.type` |
| `message_name` | 命名控制消息的 `data.name`，如 `run_snapshot`、`agent_loop_waiting` |
| `is_checkpoint_created` / `checkpoint_pause_reason` / `checkpoint_status` | 检查点创建消息的识别与字段 |

事件名共 11 个（`message`、`heartbeat`、`error`、`close`、`custom`、`bytes`、`tool_call`、`file_written`、`client_tool`、`mcp_tool`、`built_in`），完整说明见[传输协议参考](protocol.md#事件封套与-11-类事件)。其中只有 `client_tool`、`mcp_tool`、`built_in` 会由 SDK 在本地派发执行；`tool_call` 是平台侧工具调用的通知，SDK 只透出。

**队列与背压**。每个会话有一个容量为 `event_queue_size`（默认 256）的有界队列：

- 队列满时，入队会先丢弃队列中的一条心跳给新事件腾位；`session.dropped_heartbeats` 记录被丢弃的心跳数。心跳可丢，业务事件不丢。
- 没有心跳可丢时，生产者阻塞在入站处，不再从网络读取——这就是背压。消费者读得慢，平台侧的事件会在连接缓冲里等待，不会在本地无限堆积。
- 暂停、取消、中断需要投递结束标记时，若队列已满且没有心跳可丢，会替换掉队列中最旧的一条事件并打印 WARN，以保证结束标记一定送达。

**错误如何到达调用方**。`error` 事件会被正常放入队列供读取，同时会话记住它作为终态错误；流随后结束时，会话置 `ERROR` 并把异常从迭代器抛出：`data.type="license_expired"` 抛 `LicenseExpiredError`，其他抛 `ProtocolError("Agent error: ...")`。如果服务端在 `error` 之后直接以错误关闭码断开，调用方看到的会是 `StreamClosedError`。流 Hook 的 `on_error` 总会先于异常收到通知。

**中途退出的后果**。在 `async for` 中 `break` 不会停止任何东西：生产者任务继续读流、工具继续执行、结果继续回报，直到队列填满后生产者阻塞。`SessionStream.aclose()` 等价于 `await session.interrupt()`，只中断本地资源，平台上的 run 不会被取消。要真正停止执行，必须显式调用 `await session.cancel()`；只想停下来稍后续跑，调用 `await session.pause()`。

### 执行控制

| 方法 | 作用范围 | 语义 |
|------|----------|------|
| `pause()` | 服务端 + 本地 | 请求服务端暂停当前 run，会话进入 `PAUSING`，服务端确认后落 `PAUSED` |
| `cancel()` | 服务端 + 本地 | 请求服务端取消当前 run 并清理本地流资源，落 `CANCELLED` |
| `attach()` | 服务端 | 重接原 run 的事件流，不创建新执行 |
| `resume(checkpoint=None)` | 服务端 | 从可续跑 checkpoint 续跑，不创建新执行 |
| `retry()` | 服务端 | 创建新 run：平台已持久化时发送「请继续完成上面的任务」，否则重发上一条输入 |
| `repeat()` | 服务端 | 创建新 run，复用上一轮输入模板重做一遍 |
| `interrupt()` | 仅本地 | 取消本地执行与流资源，落 `INTERRUPTED`；对 `PAUSED`/`SUSPENDED` 会话是空操作 |
| `recover_report(entry)` | 服务端 | 仅重交已保存的检查点结果，不重新执行工具 |
| `wait(timeout=None)` | 本地 | 等待当前流结束；超时返回 `False`，结束返回 `True` |
| `aclose()` | 本地 | 中断会话、停止该会话的后台进程、触发 `SessionHook.on_close` |

各操作的前置状态、时序与恢复决策见[执行控制与恢复](execution-control.md)。

### 审批、状态与等待

```python
from taiyiagent import EventType, SessionState


async def consume(session) -> None:
    async for event in session.chat("把当前目录的文件整理成一份清单并保存为 list.md"):
        if event.message_text is not None:
            print(event.message_text, end="")
        elif event.event in {EventType.CLIENT_TOOL, EventType.MCP_TOOL, EventType.BUILT_IN}:
            call_id = event.data["function"]["id"]
            session.approve(call_id)  # 或 session.deny(call_id, "not allowed")
    print(session.session_id, session.state, session.run_context.run_id)


finished = await session.wait(timeout=30)
```

`approve(call_id)` / `deny(call_id, reason=None)` 是同步方法，返回 `bool`：未知或重复的回执返回 `False`，`False` 不表示「拒绝成功」。审批请求在工具事件对消费者可见之前就已登记，因此读到工具事件后可以立即裁决。等待超时（`permission_timeout`）不是拒绝：工具收到一条带超时说明的失败结果并回报平台，模型可据此换方案。

`wait()` 在没有活跃流时直接返回 `True`；调用方任务被取消时按 asyncio 语义传播 `CancelledError`。

### 会话级 Hook

```python
session = agent.session(
    "session-1",
    stream_hooks=[stream_hook],
    tool_hooks=[tool_hook],
    permission_hooks=[permission_hook],
    session_hooks=[session_hook],
)
```

会话级 Hook 只对该会话生效，并与 Agent 级 Hook 合并执行（Agent 级在前）。全局 Hook 通过 `agent.on_stream()`、`agent.on_tool()`、`agent.on_permission()`、`agent.on_session()` 注册。Hook 的异常被记录而不影响事件流；Hook 定义与工具执行链见 [Hook 与权限审批](hooks.md)。

## 会话状态

`session.state` 是 `SessionState` 枚举。下面的图只画主要迁移，完整条件见表格。

```mermaid
stateDiagram-v2
    [*] --> IDLE
    IDLE --> CONNECTING: chat() / retry() / repeat()
    CONNECTING --> STREAMING: 流建立
    STREAMING --> TOOL_CALLING: 收到工具事件
    TOOL_CALLING --> STREAMING: 工具派发结束
    STREAMING --> PAUSING: pause()
    TOOL_CALLING --> PAUSING: pause()
    CONNECTING --> PAUSING: pause()
    PAUSING --> PAUSED: 服务端暂停检查点或 close
    STREAMING --> DONE: close 且执行完成
    STREAMING --> SUSPENDED: 工具挂起检查点
    STREAMING --> DISCONNECTED: 连接在 close 前中断
    PAUSED --> RESUMING: attach() / resume()
    SUSPENDED --> RESUMING: attach() / resume()
    DISCONNECTED --> RESUMING: attach() / resume()
    ERROR --> RESUMING: attach() / resume()
    RESUMING --> STREAMING: 首个流事件
    DISCONNECTED --> RESTARTING: AUTO 确认执行丢失后的安全 start
    RESTARTING --> STREAMING: 新流建立
    STREAMING --> CANCELLED: cancel() 或服务端取消
    STREAMING --> INTERRUPTED: interrupt()
    STREAMING --> ERROR: 不可恢复错误
```

| 状态 | 含义 | 能做什么 |
|------|------|----------|
| `IDLE` | 新建、尚未执行 | `chat()`；`resume(checkpoint)` 接管平台检查点；`recover_report()` |
| `CONNECTING` | 新执行已发起，流未建立 | `pause()`、`cancel()`、`interrupt()` |
| `STREAMING` | 流已建立，正在接收事件 | 同上 |
| `TOOL_CALLING` | 至少一个本地工具正在执行 | 同上；工具结束自动回到 `STREAMING` |
| `PAUSING` | `pause()` 已被服务端受理，等待检查点 | `cancel()`；通常很快进入 `PAUSED` |
| `PAUSED` | run 在平台侧暂停，存在用户检查点 | `resume()`/`resume(checkpoint)`、`retry()`、`repeat()`、`cancel()`；`interrupt()` 为空操作 |
| `SUSPENDED` | run 等待外部工具最终结果（工具挂起） | `cancel()`；结果齐备后由平台驱动恢复；`interrupt()` 为空操作 |
| `RESUMING` | attach/resume 已发起，等待首个流事件 | `cancel()` |
| `DISCONNECTED` | 连接中断且 `MANUAL` 下由调用方决定下一步 | `attach()`、`resume()`、`retry()`、`repeat()`、`chat()` |
| `RESTARTING` | AUTO 确认执行丢失，正在安全重启 | 自动进入新流 |
| `DONE` | 执行完成 | `chat()`、`retry()`、`repeat()` |
| `CANCELLED` | 已取消 | `chat()`、`retry()`、`repeat()` |
| `INTERRUPTED` | 本地已中断 | `chat()`、`retry()`、`repeat()` |
| `ERROR` | 不可恢复错误，异常已抛给消费者 | `chat()`、`retry()`、`repeat()`、`attach()`、`resume()` |

几个容易误判的点：

- `DONE` 只在服务端 `close` 且没有更高优先级的冻结事实时才落。用户暂停检查点、工具挂起检查点、attach 冻结快照、网络冻结都会优先于「close 即完成」的判断。
- 会话落终态或进入 `PAUSED`/`SUSPENDED`/`DISCONNECTED` 后从 Agent 登记表移除，`agent.sessions.get(session_id)` 不再返回它，但会话对象本身仍可调用 `chat()` 等入口继续使用。
- 会话关闭（`aclose()`）后再调用任何入口都抛 `SessionClosedError`。

## 多会话并行

```python
import asyncio
import os

from taiyiagent import TaiyiAgent


async def consume(session, message: str) -> None:
    async for event in session.chat(message):
        if event.message_text is not None:
            print(f"[{session.session_id}] {event.message_text}", end="")


async def main() -> None:
    async with TaiyiAgent(
        base_url=os.environ["TAIYIFLOW_BASE_URL"],
        api_key=os.environ["TAIYIFLOW_API_KEY"],
        flow_id=os.environ["TAIYIFLOW_FLOW_ID"],
    ) as agent:
        sessions = [agent.session(f"session-{index}") for index in range(3)]
        await asyncio.gather(
            *(consume(session, f"任务 {index}") for index, session in enumerate(sessions))
        )


asyncio.run(main())
```

每个会话拥有独立连接、有界队列、RunContext、审批和取消状态；一个会话的慢消费只会在它自己的队列上产生背压，不影响其他会话。并发数受 `max_session_concurrency` 或服务端配额约束；多个会话共享同一个 `workspace`，文件写入可能互相覆盖，需要隔离时为每个 Agent 配置不同的 `workspace`。

## REST 能力面

除对话外，`TaiyiAgent` 暴露以下 REST 客户端属性，全部异步、共用同一个鉴权与超时配置：

| 属性 | 用途 |
|------|------|
| `session_api` | 平台会话与消息查询；`sessions` 是本地会话管理器，两者不同 |
| `session_groups` | 会话分组查询、创建、更新、删除与移动会话 |
| `models` | Flow 可用模型列表 |
| `skills` / `memories` / `config` | 技能、记忆与服务端配置 |
| `files` | 文件上传与下载；`session_id` 走 query 参数；上传响应兼容 camelCase `flowId` 与 snake_case `flow_id` |
| `flow_metadata_api` | Flow Metadata；带缓存的入口是 `await agent.get_flow_metadata(flow_id_or_name=None, refresh=False)` |
| `mcp_servers` | 平台 MCP server 配置 |
| `collaboration_tasks` / `schedules` | 协同任务与定时任务，见[协同插件](collaboration.md) |
| `execution` | run 执行控制（`pause`/`cancel`）与可恢复 checkpoint 查询（`list_resumable(flow_id, session_id)`） |
| `suspended_tools` | 挂起工具调用的查询、投票与登录态回填，见[传输协议参考](protocol.md#回填、查询与投票) |
| `external_tool_results` | 外部系统回填挂起工具最终结果的通道 |
| `tool_call_records` | 平台工具调用记录查询（死信对账依据） |
| `notifications` | 平台通知 REST 兜底：`recent(limit)`、`mark_read(notification_id)` |
| `intentions` | run/message 意图记录（`for_run`/`for_message`）；404 返回 `None`，403 等抛出 |
| `client_directory` | 远程派发目录：`online_desktops()`、`principals()`；派发前需自行过滤 `can_receive_task=false` 的连接 |
| `quota_credits` | 配额/积分预检：`current_usage()`、`check_quota(required_credits>=1)`、`balance(owner_appid=None)`、`check_credits(model_key, ...)`；不足时返回 HTTP 200 且 `passed=false`/`pass=false` |
| `probes` | `health()`、`health_check()`、`version()` 均需登录态（网关拦截匿名访问） |
| `agent_apps` / `agent_plugins` | 只读应用/插件目录（`list`/`get`） |
| `rest` | 底层异步 REST 客户端（`get`/`post`/`patch`/`delete` 等） |

REST 错误统一抛 `ApiError`，保留 `status_code`、`detail`、`method`、`path`，以及响应头 `x-taiyiflow-error-code` 对应的 `error_code`；判断失败原因时使用这些结构化字段，不要匹配错误文案。异常层级与网关登录页的处理见[传输协议参考](protocol.md#错误结构)。

后端没有 Java SDK `ScheduleClient.getRun()` 对应的路由，Python SDK 不提供该能力。

## 常见误区

- **把 `break` 或 `stream.aclose()` 当成停止执行**。两者都只影响本地消费；平台上的 run 会继续。要停止必须 `cancel()`，要稍后续跑用 `pause()`。
- **对同一会话并发调用控制方法**。`pause()` 只接受 `CONNECTING`/`STREAMING`/`TOOL_CALLING`，`cancel()` 不接受已结束的状态，`chat()` 不接受执行中状态；状态不符抛 `SessionConflictError`，不是排队等待。
- **把 `approve()` 返回 `False` 当作拒绝成功**。`False` 表示回执无效（未知或重复的 `call_id`、等待已结束）。
- **手动调用 `retry()` 来「修复」一次结果回报失败**。工具已执行但结果未送达时，正确做法是 Outbox 补传与死信对账；`retry()` 会创建新 run 并可能重复副作用。
- **多进程共用同一个 `session_id`**。平台限制同一会话同时只有一个活跃 run；对话 WS 关闭码 `4009` 表示会话执行冲突，并行任务应使用不同的 `session_id`。
- **在 `async with TaiyiAgent` 之外持有会话**。Agent 关闭时会中断所有会话并关闭 HTTP 客户端，之后再使用会话会得到 `SessionClosedError` 或传输错误。

遇到具体报错时，按[故障排查](troubleshooting.md)中的症状索引定位。
