# API 参考

本页是 SDK 公开 API 的索引：说明哪些名称承诺兼容、它们按用途如何分组、从哪里导入，以及异常如何组织。逐个类与方法的参数说明、类型标注和 docstring 由 pdoc 从源码生成，不在本页重复。

<script setup>
import { withBase } from 'vitepress'
const apiHref = withBase('/api/index.html')
</script>

<a :href="apiHref">打开完整 API 参考 →</a>

## 生成与更新

API 参考是构建产物，不随仓库提交。本地生成：

```bash
python -m pip install -e '.[docs]'
make docs-api          # 等价于 python scripts/build_api_docs.py
```

`scripts/build_api_docs.py` 对 `src/taiyiagent` 运行 pdoc，并显式列出 `taiyiagent.worker`、`taiyiagent.collaboration`、`taiyiagent.observability`、`taiyiagent.otel` 四个未被包根自动导入的子模块，结果写入 `docs/public/api/`。VitePress 构建时把该目录作为静态资源原样复制；文档工作流在每次构建前重新生成，线上内容对应当前 main 分支的代码。

不要手工修改 `docs/public/api/` 下的文件。新增或修改公共 API 时，更新源码中的类型标注与 docstring，再重新生成。

## 稳定公共 API 边界

兼容性承诺只覆盖两部分：

- 从包根 `taiyiagent` 显式导出的名称，即 `taiyiagent.__all__`，当前 159 项（含 `__version__`）；
- 文档化的子命名空间：`taiyiagent.worker`、`taiyiagent.collaboration`、`taiyiagent.observability`、`taiyiagent.otel`。

其他模块路径（如 `taiyiagent.transport.rest`、`taiyiagent.plugins.shell`）属于内部实现，即使当前可以导入，也不承诺跨版本稳定。示例脚本中出现的 `from taiyiagent.skills import ...`、`from taiyiagent.worker.cli import run_worker` 等写法，其名称已在稳定命名空间中导出，但请优先从包根或文档化命名空间导入。

判断某个名称是否稳定：

```python
import taiyiagent

print("TaiyiAgent" in taiyiagent.__all__)  # True
print(taiyiagent.__version__)  # 当前安装版本
```

## 包根导出分组

### 智能体与会话

| API | 说明 |
|-----|------|
| `TaiyiAgent` | 门面：配置校验、资源所有权、插件与权限装配、REST 客户端入口；`session()` 创建会话，`register_tool()` 注册工具，`on_stream()` / `on_tool()` / `on_permission()` / `on_session()` 注册全局 Hook，`aclose()` 幂等关闭，支持 `async with` |
| `AgentSession` | 单会话：`chat()`、执行控制（`pause` / `cancel` / `interrupt`）、恢复（`attach` / `resume` / `retry` / `repeat` / `recover_report` / `attach_waiting`）、审批（`approve` / `deny`）、`wait()`；只读属性 `session_id`、`state`、`run_context`、`dropped_heartbeats` |
| `SessionStream` | `chat()` 等返回的单一异步事件流：`async for`、`wait(timeout)`、`aclose()`（等价于 `interrupt()`） |
| `SessionState` | 会话状态机，14 个状态：`idle`、`connecting`、`streaming`、`tool_calling`、`pausing`、`paused`、`resuming`、`cancelled`、`disconnected`、`restarting`、`done`、`interrupted`、`error`、`suspended` |
| `StreamEvent` / `EventType` | 11 类流事件与便捷属性（`message_text`、`error_message`、`is_tool`、`is_close` 等） |
| `ChatRequest` / `RequestDefaults` / `ImageGeneration` | 首帧请求模型、Agent 级请求默认值、图像生成开关 |
| `RunContext` / `ResumableCheckpoint` | 执行关联上下文（run、checkpoint、工具绑定快照、恢复代次）与可续跑检查点 |
| `RecoveryPolicy` / `StreamProtocol` / `CloseCode` | 恢复策略（`manual` / `auto`）、流协议（`auto` / `sse` / `websocket`）、WebSocket 关闭码枚举 |
| `load_client_instructions` | 从指定目录加载项目指令文件，返回首帧 `client_instructions` 所需的结构 |
| `validate_files` | 上传前批量预检本地文件，不产生上传 |

### Hook 与权限

| API | 说明 |
|-----|------|
| `StreamHook` / `ToolExecutionHook` / `PermissionHook` / `SessionHook` | 四类 Hook 的基类，子类按需覆盖异步方法 |
| `PermissionPolicy` | `READONLY` / `CONFIRM` / `AUTO` 三档策略 |
| `PermissionSettings` | 细粒度设置：策略、规则列表、写确认方式、浏览器权限模式、按工具类别的策略覆盖 |
| `PermissionRule` / `PermissionRuleAction` | 规则（动作、工具名、命令前缀）与动作（`ALLOW` / `ASK` / `DENY`） |
| `PermissionGate` | 内置权限判定引擎，实现 `PermissionHook`，可单独调用 `decide()` / `evaluate()` |
| `ToolCategory` | 工具类别：`FILE`、`SHELL`、`BROWSER`、`SCHEDULE`、`SKILL` |
| `WriteConfirmation` / `BrowserPermissionMode` | 写操作确认方式（`CONFIRM` / `DIRECT`）与浏览器权限模式 |
| `Approval` / `ApprovalBroker` / `PermissionDecision` / `PermissionResult` | 审批等待、登记与裁决结果模型 |

### 工具与插件

| API | 说明 |
|-----|------|
| `ToolCall` / `ToolResult` / `ToolDecisionResult` | 工具调用、执行结果与权限裁决的协议模型；`ToolResult.ok()` / `ToolResult.fail()` 构造结果 |
| `ToolDefinition` / `ToolCategory` / `ToolExecutionContext` | 工具定义（名称、描述、JSON Schema）与执行上下文（会话、run、工作目录、取消标记） |
| `PluginManager` | 工具注册表：`register()`、`execute()`、`definitions`、`tool_names` |
| `ToolDispatcher` / `ToolResultReporter` | 权限 → Hook → 执行 → 回报的调度链，以及 REST 结果回报 |
| `InMemoryReportOutbox` / `FileReportOutbox` / `OutboxLimits` / `OutboxEntry` / `OutboxStatus` / `OutboxType` | 有界瞬态结果 Outbox 及其记录与状态 |
| `CheckpointToolResultsAdapter` / `PlatformResultReconciler` / `ReconcileVerdict` / `ReportOutcome` / `ReportStatus` | 检查点结果回填、与平台调用记录对账、回报结果 |
| `AskUserPlugin` / `TodoPlugin` / `SessionContextPlugin` / `MediaUnderstandingPlugin` / `ScheduleTools` / `ScheduleRoute` | 内置插件 |
| `ImageUnderstandingService` / `InteractionImage` / `InteractionQuestion` | 媒体理解服务与交互载荷模型 |
| `UserInteractionHandler` / `UserInteractionRequest` / `UserInteractionResponse` | `ask_user` 等交互工具的处理器接口与请求响应模型 |

### 技能与 MCP

| API | 说明 |
|-----|------|
| `SkillSupplier` / `SkillSupplyPolicy` / `SkillSupplySnapshot` / `SkillQuery` / `SkillSelection` | 按请求供应技能包 |
| `SkillRegistry` / `SkillSource` / `FileSystemSkillProvider` / `PlatformSkillProvider` / `BundledSkillProvider` | 技能来源与注册表 |
| `SkillManager` / `SkillSynchronizer` / `SkillSyncMode` / `SkillSyncStatus` / `SkillLimits` / `SkillTools` | 技能管理、同步与模型可调用的技能工具 |
| `SkillDefinition` / `ClientSkillDefinition` / `ClientSkillFile` / `ClientSkillPackage` / `SkillDocumentParser` | 技能包结构与 `SKILL.md` 解析 |
| `StreamableHttpMcpClient` / `StdioMcpClient` / `StdioMcpManager` / `StdioMcpServerConfig` / `StdioMcpPolicy` / `McpTool` / `McpError` | MCP 接入、stdio 安全策略与协议错误 |

### 传输与 REST 客户端

这些类大多通过 `TaiyiAgent` 的属性获得，无需自行构造：

| API | 说明 |
|-----|------|
| `SessionClient` / `SessionGroupClient` | 平台会话、消息与分组 |
| `ConfigClient` / `ServiceConfig` / `FlowMetadataClient` / `FlowMetadata` / `LicenseSummary` | 服务端配置、Flow Metadata 与授权摘要 |
| `ModelsClient` / `MemoryClient` / `SkillClient` / `FileClient` / `UploadedFile` | 模型列表、记忆、技能与文件上传下载 |
| `ScheduleClient` / `NotificationClient` / `NotificationReadResult` / `CollaborationTaskClient` | 定时任务、通知与协同任务 |
| `McpServerClient` | 平台 MCP server 配置 |
| `SuspendedToolCallClient` / `ExternalToolResultClient` / `WaitingToolCall` / `ToolSuspendPayload` / `ToolSuspendAck` / `SuspendedToolResultItem` / `SuspendedToolResultSubmitResult` | 工具挂起调用的查询、回填与确认 |
| `ToolCallRecordClient` / `ToolCallRecord` | 平台工具调用记录（对账依据） |
| `FlowRunClient` / `FlowRunTask` / `FlowRunResult` / `FlowRunPollOptions` | 非流式调用 Flow |
| `Delivery` / `JsonObject` / `JsonValue` | 协议载荷类型别名 |

`TaiyiAgent` 上可用的 REST 入口一览见[智能体与会话](agent-and-session.md#rest-能力面)。

### 协同与浏览器

| API | 说明 |
|-----|------|
| `CollaborationPlugin` | 协同 WebSocket 连接：接收任务、取消、恢复请求、通知与调度事件，手动回报状态与结果 |
| `TaskDispatch` / `TaskCancel` / `ResumeRequest` / `ReleasePush` | 协同任务协议模型 |
| `SchedulePlugin` | 在 agent 内响应平台的定时任务派发 |
| `BrowserRuntime` / `BrowserSettings` / `BrowserMode` / `BrowserNetworkPolicy` / `BrowserPermissionMode` | 可选 Chromium 运行时；`BrowserSettings.disabled()` 为默认值，`BrowserMode` 取 `DISABLED` / `HEADLESS` / `REMOTE_CDP` |

### 可观测性

| API | 说明 |
|-----|------|
| `setup_json_logging(level, stream)` | 把 `taiyiagent` 命名 logger 配置为 JSON 行输出（默认 stdout）；只影响该 logger，不触碰 root logger，库代码不会自动调用 |
| `JsonLogFormatter` | 单条记录的 JSON 格式化器；`message` 与 `exception` 脱敏，`session_id` / `run_id` / `tool_name` 经 `extra=` 提供时输出 |
| `RedactingFormatter` | 纯文本格式化器；消息与异常 traceback 统一脱敏，供保留文本 handler 的调用方显式挂载 |

## 子命名空间

### `taiyiagent.worker`

数字员工相关 API，共 49 个导出名称。核心入口：

| API | 说明 |
|-----|------|
| `DigitalWorker` | 常驻数字员工：`start()` / `pause()` / `resume()` / `drain(timeout)` / `wait()` / `aclose()`；只读属性 `state`、`is_connected`、`principal_id`、`active_task_count`；`execute()` 直接执行单个任务 |
| `WorkerRuntime` / `WorkerState` | 任务运行时与状态：`online` / `busy` / `paused` / `offline` |
| `WorkerAuth` | 认证基类；`api_key()` / `jwt()` / `persistent_token()` / `sso_ticket()` 工厂构造 |
| `WorkerIdentity` / `WorkerRole` / `Ability` | 身份模型、角色（`collaboration_worker` / `primary_cli`）与能力声明 |
| `WorkerIdentityValidator` / `WorkerRegistrar` | 使用方实现的身份校验与登记接口 |
| `WorkerHook` / `WorkerEvent` / `WorkerEventKind` | 观察点：`on_ready` / `on_task_start` / `on_task_finish` / `on_task_waiting` / `on_notification` / `on_error` / `on_stop` / `on_event`；事件类别为 `connection` / `task` / `outbox` / `error` |
| `TaskExecutor` / `TaskExecutionState` / `TaskReporter` / `PlatformTaskReporter` | 任务执行器、任务状态（`queued` / `running` / `paused` / `success` / `failed` / `timeout` / `cancelled` / `report_unknown`）与平台回报 |
| `WorkerTaskHandler` / `AgentSessionTaskHandler` | 自定义任务处理接口与默认的「任务路由到 flow 会话」实现 |
| `WorkerConfig` / `WorkerConfig.load(path)` | YAML 配置加载；命令行入口为 `taiyiagent-worker` |
| `EncryptedFileCredentialStore` / `PersistentCredentials` | 独立加密凭证存储，需要 `worker` extra |

### `taiyiagent.collaboration`

协同连接的底层接口，供需要自行组织任务状态机的调用方使用：`CollaborationPlugin`、`SchedulePlugin`、`TaskDispatch`、`TaskCancel`、`ResumeRequest`、`ReleasePush`、`ScheduleCancel`，以及角色与能力常量 `ROLE_COLLABORATION_WORKER`、`ROLE_PRIMARY_CLI`、`WORKER_CAPABILITIES`。除 `ScheduleCancel` 与三个常量外，其余名称同时从包根导出。

### `taiyiagent.observability`

与包根导出的三个日志类相同：`setup_json_logging`、`JsonLogFormatter`、`RedactingFormatter`。

### `taiyiagent.otel`

需要 `otel` extra，核心包不依赖 OpenTelemetry：

| API | 说明 |
|-----|------|
| `setup(agent=None, *, tracer_provider=None, meter_provider=None, worker=None)` | 为 agent 和/或 worker 附加 span 与 metric，返回 `OtelIntegration`；`agent` 与 `worker` 至少提供一个，重复对同一目标 setup 抛 `ConfigurationError` |
| `OtelIntegration` | 布线句柄；`aclose()` 同步且幂等，`agent.aclose()` 会自动调用 |

span 与 metric 清单、OTLP 接入方式见[可观测性](observability.md#opentelemetry)。

## 异常层级

所有 SDK 异常继承自 `TaiyiFlowError`，定义在 `taiyiagent.errors`，例外是 WebSocket 流异常与 FlowRun 异常（定义在 `taiyiagent.transport`）和 `McpError`（定义在 `taiyiagent.mcp`）。

```text
TaiyiFlowError
├── ConfigurationError            # 构造参数或配置非法，同时是 ValueError
├── TransportError
│   ├── AuthenticationError       # 401 / 令牌失效
│   ├── ApiError                  # REST 非 2xx，保留 status_code、detail、detail_code、method、path
│   ├── LicenseError              # 授权硬限制（code + detail）
│   │   ├── LicenseExpiredError
│   │   └── LicenseTerminalLimitError
│   ├── StreamConnectionError     # 流连接建立失败（taiyiagent.transport）
│   ├── StreamClosedError         # WS 异常关闭，带 close_code（taiyiagent.transport）
│   └── FlowRunError              # 非流式 FlowRun 失败
│       ├── SubmissionUnknownError
│       └── FlowRunTimeoutError
├── ProtocolError                 # 帧 / JSON / 事件结构非法，或流中的 error 事件
├── SessionClosedError            # 会话已关闭后继续操作
├── SessionConflictError          # 同会话执行冲突、并发上限、会话 ID 重复
├── ToolExecutionError
│   └── ApprovalTimeoutError
├── RecoveryError
│   ├── OutboxError               # Outbox 容量 / 损坏
│   └── ReportConflictError       # 终态回报冲突
└── McpError                      # MCP 协议 / 策略错误
```

使用要点：

- 异常消息默认脱敏，覆盖 `__TOKEN__` 查询参数、`Authorization: Bearer/Basic` 头、`api_key` / `access_token` / `persistent_token` 键值与 URL 中的用户信息。
- 分支处理使用异常类型与结构化字段：`ApiError.status_code`、`ApiError.detail_code`、`LicenseError.code`、`StreamClosedError.close_code`。不要匹配本地化错误文本。
- `ConfigurationError` 同时是 `ValueError`，只应在构造阶段出现；运行期出现说明调用顺序有误。
- `asyncio.CancelledError` 不是 `TaiyiFlowError` 的子类，SDK 按取消语义传播，不会包装或吞掉。

## 相关文档

- [智能体与会话](agent-and-session.md)：构造参数表与用法示例
- [钩子（Hook）体系与权限审批](hooks.md)
- [内置工具插件](plugins.md)
- [执行控制与恢复](execution-control.md)
- [数字员工](digital-worker.md)
- [可观测性](observability.md)：日志、Worker 事件与 OpenTelemetry
- [传输协议参考](protocol.md)
- [版本策略](versioning.md)：SemVer、0.x 例外与废弃流程
- [从 Java SDK 迁移](migration-from-java.md)
- [故障排查](troubleshooting.md)
