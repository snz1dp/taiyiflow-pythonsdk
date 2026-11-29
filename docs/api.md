# API 参考

完整 API 参考由 [pdoc](https://pdoc.dev) 从源码类型标注与 docstring 生成，覆盖 `taiyiagent` 包根导出的全部公共 API 与内部模块。

<script setup>
import { withBase } from 'vitepress'
const apiHref = withBase('/api/index.html')
</script>

<a :href="apiHref">打开完整 API 参考 →</a>

::: tip 生成与更新
API 参考是构建产物，不随仓库提交。本地生成：

```bash
python -m pip install -e '.[docs]'
make docs-api          # 等价于 python scripts/build_api_docs.py
```

生成结果位于 `docs/public/api/`，VitePress 构建时作为静态资源原样复制；`docs.yml` 工作流在构建文档前自动重新生成，线上站点始终对应当前 main 分支代码。
:::

## 稳定公共 API 边界

只有从包根 `taiyiagent` 显式导出的名称（`taiyiagent.__all__`，当前 148 项）承诺兼容性；内部模块路径（如 `taiyiagent.transport.rest`）不承诺跨版本稳定。核心入口按用途分组如下。

### 智能体与会话

| API | 说明 |
|-----|------|
| `TaiyiAgent` | 门面：配置、资源所有权、REST 客户端入口，`async with` 管理生命周期 |
| `AgentSession` | 单会话：`chat()`、执行控制（`pause`/`cancel`/`interrupt`）、恢复（`attach`/`resume`/`retry`/`repeat`）、审批（`approve`/`deny`） |
| `SessionStream` | `chat()` 等返回的单一异步事件流，支持 `async for`、`wait()`、`aclose()` |
| `SessionState` | 会话状态机（`idle`/`streaming`/`paused`/`done` 等 13 态） |
| `StreamEvent` / `EventType` | 11 类流事件与便捷属性（`message_text`、`error_message`、`is_tool()` 等） |
| `ChatRequest` / `RequestDefaults` | 首帧请求模型与 Agent 级请求默认值 |
| `RunContext` / `ResumableCheckpoint` | 执行关联上下文与可续跑检查点 |

### Hook 与权限

| API | 说明 |
|-----|------|
| `StreamHook` / `ToolExecutionHook` / `PermissionHook` / `SessionHook` | 四类 Hook；经 `agent.on_stream()` / `on_tool()` / `on_permission()` / `on_session()` 注册 |
| `PermissionPolicy` / `PermissionSettings` / `PermissionRule` | `READONLY` / `CONFIRM` / `AUTO` 策略、规则与类别覆盖 |
| `Approval` / `ApprovalBroker` / `PermissionDecision` | 审批等待与裁决 |

### 工具与插件

| API | 说明 |
|-----|------|
| `ToolCall` / `ToolResult` / `ToolDefinition` / `ToolCategory` | 工具协议模型 |
| `PluginManager` / `ToolDispatcher` / `ToolResultReporter` | 插件注册、调度与 REST 结果回报 |
| `TodoPlugin` / `AskUserPlugin` / `MediaUnderstandingPlugin` 等 | 内置插件 |
| `InMemoryReportOutbox` / `FileReportOutbox` / `OutboxLimits` | 有界瞬态结果 Outbox 与容量约束 |

### 可观测性

| API | 说明 |
|-----|------|
| `setup_json_logging(level, stream)` | 显式把 `taiyiagent` 命名 logger 配置为 JSON 行输出（默认 stdout）；库代码不自动调用，不触碰 root logger |
| `JsonLogFormatter` | 单条记录的 JSON 格式化器；`message`/`exception` 脱敏，`session_id`/`run_id`/`tool_name`/`duration_ms` 经 `extra=` 提供时输出 |
| `RedactingFormatter` | 纯文本格式化器；消息与异常 traceback 统一脱敏，供保留文本 handler 的调用方显式挂载 |

可选 OpenTelemetry 集成从 `taiyiagent.otel` 导入（需 `otel` extra，核心包不依赖）：

| API | 说明 |
|-----|------|
| `taiyiagent.otel.setup(agent=None, *, tracer_provider=None, meter_provider=None, worker=None)` | 显式附加 span 与 metric，返回 `OtelIntegration`；重复 setup 同一目标抛 `ConfigurationError` |
| `taiyiagent.otel.OtelIntegration` | 布线句柄；`aclose()` 同步且幂等，`agent.aclose()` 自动调用 |
| `taiyiagent.otel.wrap_mcp_client(client, integration, transport)` | 为 MCP 客户端实例附加 `mcp.call` span |

span 与 metric 清单、OTLP 接入与边界见[可观测性](observability.md)。

### 技能与 MCP

| API | 说明 |
|-----|------|
| `SkillSupplier` / `SkillManager` / `SkillRegistry` / `SkillSynchronizer` | SKILL 来源、供应、管理与同步 |
| `FileSystemSkillProvider` / `PlatformSkillProvider` / `BundledSkillProvider` | 三类技能来源 |
| `StreamableHttpMcpClient` / `StdioMcpClient` / `StdioMcpPolicy` | MCP 接入与 stdio 安全策略 |

### 数字员工（`taiyiagent.worker`）

Worker 侧 API 从 `taiyiagent.worker` 导入：

| API | 说明 |
|-----|------|
| `DigitalWorker` | 常驻数字员工：`start()` / `pause()` / `resume()` / `drain()` / `aclose()` |
| `WorkerAuth` | 认证基类；`WorkerAuth.api_key()` / `jwt()` / `persistent_token()` 工厂构造 |
| `WorkerIdentity` / `WorkerIdentityValidator` / `WorkerRegistrar` | 身份模型与使用方 SPI |
| `WorkerHook` | `on_ready` / `on_task_start` / `on_task_finish` / `on_error` / `on_stop` / `on_event` 观察点 |
| `WorkerEvent` / `WorkerEventKind` | 统一事件快照（连接/任务/Outbox/错误），经 `on_event` 分发，供告警集成 |
| `TaskExecutor` / `TaskExecutionState` / `PlatformTaskReporter` | 任务执行器与平台回报 |
| `WorkerConfig.load(path)` | YAML 配置加载；CLI 入口为 `taiyiagent-worker` 命令 |
| `EncryptedFileCredentialStore` / `PersistentCredentials` | 独立加密凭证存储（`worker` extra） |

任务协议模型 `TaskDispatch` / `TaskCancel` 从包根 `taiyiagent` 导出。

### 异常层级

```text
TaiyiFlowError
├── ConfigurationError            # 构造参数非法（同时是 ValueError）
├── TransportError
│   ├── AuthenticationError       # 401 / 令牌失效
│   ├── ApiError                  # REST 非 2xx，保留 status_code 与 detail_code
│   ├── LicenseError              # 授权硬限制（code + detail）
│   │   ├── LicenseExpiredError
│   │   └── LicenseTerminalLimitError
│   ├── StreamClosedError         # WS 异常关闭（建连失败为 StreamConnectionError，
│   │                             #   两者在 taiyiagent.transport.websocket 导出）
│   └── FlowRunError
│       ├── SubmissionUnknownError
│       └── FlowRunTimeoutError
├── ProtocolError                 # 帧 / JSON / 事件结构非法
├── SessionClosedError            # 会话已关闭后继续操作
├── SessionConflictError          # 同会话执行冲突（关闭码 4009）
├── ToolExecutionError
│   └── ApprovalTimeoutError      # ASK 审批超时
├── RecoveryError
│   ├── OutboxError               # Outbox 容量 / 损坏
│   └── ReportConflictError       # 终态回报冲突
└── McpError                      # MCP 协议 / 策略错误
```

异常消息默认脱敏（`__TOKEN__`、`Authorization: Bearer/Basic`、`api_key` / `access_token` / `persistent_token` 键值与 JSON 形式、URL userinfo），分支处理应使用异常类型与 `ApiError.status_code` / `detail_code`，不要匹配本地化错误文本。

## 相关文档

- [智能体与会话](agent-and-session.md)：构造参数与用法示例
- [钩子（Hook）体系与权限审批](hooks.md)
- [执行控制与恢复](execution-control.md)
- [数字员工](digital-worker.md)
- [可观测性](observability.md)：日志、Worker 事件与 OpenTelemetry
- [传输协议参考](protocol.md)
- [版本策略](versioning.md)：SemVer、0.x 例外与废弃流程
- [从 Java SDK 迁移](migration-from-java.md)
- [故障排查](troubleshooting.md)