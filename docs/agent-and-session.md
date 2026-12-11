# 智能体与会话

`TaiyiAgent` 是 SDK 主入口，一个实例绑定一个业务 Flow；`AgentSession` 表示独立会话，提供流式对话、执行控制与审批裁决。SDK 只提供 `asyncio` 原生 API，不维护隐式创建事件循环的同步镜像。

## 创建 TaiyiAgent

```python
from taiyiagent import TaiyiAgent

agent = TaiyiAgent(
    base_url="https://your-platform.example.com",
    api_key="your-api-key",
    flow_id="my-agent-flow",
)
```

推荐使用 `async with TaiyiAgent(...)` 管理生命周期；手动创建时必须在最后调用 `await agent.aclose()`。

### 连接与身份

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `base_url` | 必填 | 平台地址 |
| `api_key` | 与 `access_token` 二选一 | 静态 API Key |
| `access_token` | 无 | 动态令牌函数，每次请求读取最新值 |
| `flow_id` | 服务端默认 Flow | 首次执行异步解析 `/api/v1/config`；显式值优先 |
| `client_id` | 本地持久化标识 | 客户端标识 |
| `device_id` | 回退 `client_id` | 设备标识 |
| `identity_path` | 默认身份文件位置 | 自定义客户端标识文件 |
| `client_type` | `device` | 首帧客户端类型：`web`、`device`、`cli` 或 `desktop`；显式请求值优先且跨 resume/retry 持久。服务端按 `client_type` 合并内置技能：`web`/`desktop` 合并完整领域技能集，`cli` 合并 echarts/mermaid，`device` 当前仅合并基础 `all` 列表（后端无 `device` 专属技能键），改动此值会影响平台侧技能目录 |
| `timeout` | 30 秒 | REST 请求超时 |
| `connect_timeout` | 10 秒 | 流连接超时 |
| `credential_headers` | 空 | 附加凭证头 |

### 会话与流

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `max_sessions` | 100 | 本地会话上限 |
| `max_session_concurrency` | 无（用服务端配额） | 显式并发执行上限，`>=0`；`0` 阻止新对话。未设置时消费 `/api/v1/config` 的 `client_max_session_concurrency`（缺省 3，负值视为不限） |
| `event_queue_size` | 256 | 单会话有界事件队列容量 |
| `stream_protocol` | `AUTO` | `AUTO`、`SSE` 或 `WEBSOCKET` |
| `stream_idle_timeout` | 1200 秒 | 流空闲看门狗；0 关闭空闲检查 |
| `tool_execution_timeout` | 自动推导 | 工具执行期；仅在大于推导值时生效 |
| `stream_hooks` | 空 | 全局流 Hook 列表 |
| `session_hooks` | 空 | 全局会话生命周期 Hook 列表 |

AUTO 读取服务端 `stream_protocol`。WebSocket 建连失败可以回退 SSE；已建立执行不会在活跃流中盲目切换协议并重复启动。

流空闲看门狗按 Java SDK 语义推导工具执行期：`max(31 分钟, 已注册工具最大时长 + 60 秒)`，无注册时长时为 31 分钟。任一入站事件（含心跳）都会重置计时；工具事件分发期间改用工具执行期，结束后回到空闲期。`register_tool(..., max_execution_time=...)` 声明工具时长：媒体理解工具默认文档/图片 29 分钟、音视频 59 分钟，`run_subtask` 默认 1 小时。超时会话进入可恢复错误：`MANUAL` 置为 `ERROR`，`AUTO` 走正常恢复链路。

**会话并发守卫**：只在 `chat()` 新执行入口计数处于执行态的会话（`CONNECTING`/`STREAMING`/`TOOL_CALLING`/`PAUSING`/`PAUSED`/`RESUMING`/`RESTARTING`；`DISCONNECTED`/`IDLE`/`DONE` 等不计），达到上限抛 `SessionConflictError`（`Maximum concurrent executing sessions reached: N`）。`resume()`/`attach()`/`retry()`/`repeat()` 与自动恢复豁免。上限取显式 `max_session_concurrency`，否则取已缓存的 `/api/v1/config` 配额；`chat()` 是同步入口不能阻塞拉取配置，因此冷启动（配置尚未解析）的首个会话先放行，待配置解析后从第二个并发会话起在流建立前复核（拉取失败回落不限）。这是相对 Java 阻塞式入口的文档化偏差。同一工作区被多个执行态会话占用时打印非阻断 WARN（并行执行可能覆盖文件）。

**`/api/v1/config` 缓存**：成功结果永久缓存；失败进入约 30 秒负缓存后重试，不再一次失败永久缓存。`get_service_config(refresh=True)` 强制刷新。配额访问器：`max_parallelism_subtask()`（缺失/非法→`None`，`0` 保留表示禁用 `run_subtask`，其余上限 32）、`client_max_session_concurrency()`（缺失/非法→3，显式 `0` 与负值原样返回）、`agent_auto_loop_max_rounds()`（非负整数，`0` 有效）、`max_input_tokens()`（正整数，服务端权威仅访问器不下发）、`ontology()`（严格布尔 `true`）、`license()`（`LicenseSummary | None`，授权摘要预检，见 [执行控制与恢复](execution-control.md#license-授权硬限制)）。

### 权限与工具

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `permission_policy` | `CONFIRM` | `AUTO`、`CONFIRM` 或 `READONLY` |
| `permission_settings` | 无 | 细粒度 `PermissionSettings`（规则/写确认/浏览器模式/类别策略）；未传时按 `permission_policy` 生成 |
| `permission_hook` | 无 | 替换默认策略入口的策略级 Hook |
| `permission_hooks` | 空 | 默认策略之后追加的权限 Hook 列表 |
| `permission_timeout` | 300 秒 | 本地 ASK 等待超时 |
| `workspace` | 当前目录 | File/Search/Shell 与受控子进程工作区 |
| `allowed_shell_commands` | 空 | Shell 可执行命令白名单 |
| `shell_command_timeout` | 30 秒 | 前台 Shell 命令超时（`Command timed out after Ns`）；必须为正 |
| `enable_builtin_tools` | `True` | 注册内置 File/Search/Shell 等工具 |
| `enable_media_tools` | 跟随内置工具 | 独立控制媒体理解工具 |
| `enable_request_user_action` | `False` | 注册 `request_user_action`，见[插件](plugins.md#request_user_action) |
| `tool_hooks` | 空 | 全局工具 Hook 列表 |
| `skill_supplier` | 无 | 技能供应器 |
| `default_skill_names` | 空 | 默认发送全文的技能 |
| `browser_settings` | `DISABLED` | 可选 Chromium 配置 |

未显式传 `permission_hook` 时，内置 `PermissionGate` 作为默认策略入口（按 `permission_settings` 或 `permission_policy` 生成）；显式 `permission_hook` 完全替换 gate。`permission_hooks` 是在默认策略后追加观察者或裁决者。详见 [Hook 与权限审批](hooks.md)。

### 断线恢复与 Outbox

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `recovery_policy` | `MANUAL` | `MANUAL` 或 `AUTO` |
| `recovery_max_attempts` | 2 | 自动恢复最大尝试次数 |
| `recovery_min_backoff` | 0.5 秒 | 恢复退避下限 |
| `recovery_max_backoff` | 5 秒 | 恢复退避上限 |
| `auto_restart_on_execution_loss` | `True` | 仅在确认执行丢失且无副作用不确定时允许安全 start |
| `resume_establish_timeout` | 60 秒 | RESUMING 建流后等待首个流事件的超时，0 禁用；超时按可恢复错误退避 |
| `state_dir` | 无 | 启用文件 Outbox；与 `outbox` 互斥 |
| `outbox` | 内存 Outbox | 注入自定义有界结果 Outbox |

恢复细节见 [执行控制与恢复](execution-control.md)。

### 请求默认值与项目指令

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `request_defaults` | `RequestDefaults()` | Agent 级首帧请求默认值，只填充请求中为空的字段 |
| `flow_adapter` | `None`（关闭） | 新执行请求定制回调，在默认值之后、身份装配之前调用（见下） |
| `instruction_directories` | 空（关闭） | 显式目录列表，启用后从目录加载项目指令文件 |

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
- `relation_sessions` 在配置层校验：空白条目或去重后超过 5 个直接报错；会话层再做去空白、按序去重并截断到 5 个。
- `retry()`、`repeat()` 与执行丢失后的安全 restart 复用首轮请求的选项快照，默认值变化不会导致重发漂移；`attach()`/`resume()` 不重发请求选项。
- `auto_loop_enabled=True` 且未显式指定 `auto_loop_max_rounds` 时，首帧装配回落服务端 `/api/v1/config` 的 `agent_auto_loop_max_rounds`（`0` 有效）；配置不可用时保持未指定，不阻断对话。显式值始终优先。

### flow_adapter 请求定制

`flow_adapter` 是可选的同步回调 `Callable[[ChatRequest], ChatRequest | None]`（对齐 Java `FlowAdapter.customize`），在每次**新执行**请求出站前调用：`chat()`、`retry()`、`repeat()` 与执行丢失后的安全 restart。`attach()`/`resume()` 恢复请求不经过定制。

```python
from taiyiagent import ChatRequest, TaiyiAgent


def adapter(request: ChatRequest) -> None:
    # 就地修改：默认值已应用，定制值优先于 request_defaults
    request.group_id = "my-group"


agent = TaiyiAgent(..., flow_adapter=adapter)
```

- 调用时序与 Java 一致：`request_defaults` 应用之后、客户端身份与 `execution_mode="start"` 装配之前；回调内看到的 `execution_mode` 尚未赋值。
- 返回 `None`（或无返回值）保留原请求（就地修改生效）；返回 `ChatRequest` 则替换请求，`session_id` 会被重新固定为当前会话；返回其他类型抛 `ConfigurationError`。
- 回调异常直接向调用方传播，请求不会发出；回调应保持轻量同步，不做阻塞 IO。
- 与权限/Hook 链无关：定制只改首帧请求字段，不改变工具权限、审批与回报链。

`instruction_directories` 默认关闭，不扫描用户主目录。启用后按目录加载 `CLAUDE.md`、`AGENTS.md`、`.github/copilot-instructions.md` 及对应 `.local.md` 变体，以 `client_instructions` 随首帧发送。项目文件优先级 20 排在 local 变体（优先级 25）之前，同级按目录与文件发现顺序排列：

- 单文件超过 256KB 跳过；合并内容预算 1MB（按字符计，不含合并头），超预算即停止加载剩余文件。
- 披露的 `filePath` 是相对配置目录的路径，不包含本机绝对路径。
- 调用方显式传入 `client_instructions` 时不覆盖；`attach()`/`resume()` 不加载。

## AgentSession API

### 创建会话与对话

```python
session = agent.session()  # 随机 session_id
session = agent.session("session-1")  # 指定 session_id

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

高级调用可传入 `ChatRequest`。传入完整请求时不能再组合 `tweaks`、`input_files` 或 `request_type` 覆盖参数。

### 执行控制

| 方法 | 语义 |
|------|------|
| `pause()` | 请求服务端暂停当前 run |
| `cancel()` | 请求服务端取消并清理本地流资源 |
| `attach()` | 重接原 run，不创建新执行 |
| `resume(checkpoint=None)` | 恢复可续跑 checkpoint，不创建新执行 |
| `retry()` | 明确创建新 run，按持久化状态续做或重发输入 |
| `repeat()` | 明确创建新 run，复用上一轮输入模板 |
| `interrupt()` | 只取消本地执行和流资源 |
| `recover_report(entry)` | 仅重交已保存的检查点结果，不重新执行工具 |

`resume(checkpoint)` 允许 IDLE 会话接管平台检查点（跨实例恢复入口）；无 checkpoint 的 `resume()` 与 `attach()` 仍要求 PAUSED/DISCONNECTED/ERROR。取消、确认暂停与 interrupt 会置位本轮工具取消标记；在途工具的迟到结果按代次、取消标记与会话状态短路丢弃，不回传平台。取消标记在新建流（start/resume/restart）单点重置，工具上下文携带 `task_id=call_id`。

### 审批、状态与等待

```python
accepted = session.approve(call_id)
rejected = session.deny(call_id, "not allowed")

finished = await session.wait(timeout=30)
print(session.session_id, session.state, session.run_context.run_id)
```

未知或重复审批回执返回 `False`。`wait()` 超时返回 `False`；调用方任务被取消时按 asyncio 语义传播 `CancelledError`。

### 会话级 Hook

```python
session = agent.session(
    stream_hooks=[stream_hook],
    tool_hooks=[tool_hook],
    permission_hooks=[permission_hook],
    session_hooks=[session_hook],
)
```

也可通过 `agent.on_stream()`、`agent.on_tool()`、`agent.on_permission()`、`agent.on_session()` 注册全局 Hook。

## 多会话并行

```python
import asyncio


async def consume(session, message: str) -> None:
    async for event in session.chat(message):
        if event.message_text is not None:
            print(f"[{session.session_id}] {event.message_text}", end="")


async with TaiyiAgent(...) as agent:
    sessions = [agent.session(f"session-{index}") for index in range(3)]
    await asyncio.gather(
        *(consume(session, f"任务 {index}") for index, session in enumerate(sessions))
    )
```

每个会话拥有独立连接、有界队列、RunContext、审批和取消状态。慢消费者产生背压，不会切换成无界缓冲。

## REST 能力面

| 属性 | 用途 |
|------|------|
| `session_api` | 平台会话与消息查询；`sessions` 是本地会话管理器 |
| `session_groups` | 会话分组查询、创建、更新、删除与移动会话 |
| `models` | Flow 可用模型列表 |
| `skills` / `memories` / `config` | 技能、记忆与服务端配置 |
| `files` | 文件上传与下载；`session_id` 走 query 参数（后端 FastAPI bare str 契约），上传响应兼容 camelCase `flowId`（Pydantic alias）与 snake_case `flow_id` |
| `flow_metadata_api` | Flow Metadata；也可使用 `get_flow_metadata()` 缓存接口 |
| `mcp_servers` | 平台 MCP server 配置 |
| `collaboration_tasks` / `schedules` | 协同任务与定时任务；任务状态机 `dispatched → acknowledged → running → success`，`acknowledged()` 回报受理、`progress()` 仅更新 `status_payload`（不带 `status`，避免 `running → running` 409） |
| `execution` | run 执行控制与可恢复 checkpoint |
| `tool_call_records` | 平台工具调用记录查询（死信对账依据） |
| `notifications` | 平台通知 REST 兜底：`recent(limit)`、`mark_read(notification_id)` |
| `intentions` | run/message 意图记录（`for_run`/`for_message`）；404→`None`，403 等抛出 |
| `client_directory` | 远程派发目录：`online_desktops()`、`principals()`；派发前需自行过滤 `can_receive_task=false` 的连接 |
| `quota_credits` | 配额/积分预检：`current_usage()`、`check_quota(required_credits>=1)`、`balance(owner_appid=None)`、`check_credits(model_key, ...)`；不足返回 HTTP 200 `passed=false`/`pass=false`，4003 是 WS 关闭码非 HTTP |
| `probes` | `health()`、`health_check()` 免鉴权；`version()` 保持鉴权 |
| `agent_apps` / `agent_plugins` | 只读应用/插件目录（`list`/`get`）；`download` 与 `agent_apps.icon` 为后端权威补充端点（Java SDK 未封装），插件无图标端点 |
| `rest` | 底层异步 REST 客户端 |

后端没有 Java `ScheduleClient.getRun()` 对应路由，Python SDK 不提供该伪能力。
