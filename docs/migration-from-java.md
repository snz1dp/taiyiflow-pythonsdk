# 从 Java SDK 迁移

本文面向已经使用 TaiyiFlow Java SDK、准备迁移到 Python SDK（分发名 `taiyiflow-sdk`，导入名 `taiyiagent`，要求 Python 3.12+）的开发者，说明两者在哪些层面一致、哪些层面不同，以及每个主题该怎么迁移。

## 一致的层面与不同的层面

两个 SDK 面向同一个 TaiyiFlow 后端，平台协议与可靠性语义是对齐的；差别集中在 API 形态上。

| 层面 | 状态 | 说明 |
|------|------|------|
| REST / WebSocket / SSE 契约 | 一致 | 同一套端点、事件字符串、关闭码与请求/响应字段；线上 JSON 字段名保持原样 |
| 执行控制与恢复语义 | 一致 | `pause`/`cancel` 调服务端，`interrupt` 只停本地；`attach`/`resume` 不创建新执行，`retry`/`repeat` 才创建新 run；默认 MANUAL 恢复，AUTO 带「平台不可达或副作用不确定时禁止自动 start」的守卫 |
| 工具调用链 | 一致 | 顺序固定为 `Permission -> before -> takeover 或插件 -> after -> REST 回报`；工具结果只走 `POST /api/v1/agents/client/call/result`，不经对话 WS 回传；未确认结果进入有界 Outbox，补传不重跑工具 |
| 权限三档与 READONLY 白名单 | 一致 | `auto`/`confirm`/`readonly`；READONLY 为只读白名单，名单外的工具（MCP、自定义工具、`run_subtask`）一律拒绝，显式 allow 规则可豁免 |
| Worker 契约 | 一致 | 先回报 running 才执行；平台审批为默认通道；同一 workerId 仅单实例；持久令牌只进独立加密凭证存储 |
| API 风格 | 不同 | Python 为 `snake_case`、keyword-only 构造参数、完整类型标注；Java 为 Builder + getter |
| 异步模型 | 不同 | Python 只有 `asyncio` 原生 API，没有同步镜像；Java 为线程 + 阻塞调用 / `CompletableFuture` 回调 |
| 事件消费 | 不同 | Python 的 `chat()` 返回异步迭代器，事件流是唯一消费通道，Hook 只是观察者；Java 先注册回调再 `await()` |
| 包结构 | 不同 | Java 按模块拆分为 core / plugins / worker / collaboration / browser / spring-boot-starter 多个 artifact；Python 为单一包，子模块为 `taiyiagent.worker`、`taiyiagent.collaboration`、`taiyiagent.browser`、`taiyiagent.mcp`，浏览器、Worker 加密凭证、OpenTelemetry 是可选 extra |
| 配置方式 | 不同 | Java 有 Builder、`worker.yml`、Spring starter 三层；Python 只有构造参数与 `worker.yml` 两层，没有 Spring 等价物 |

## 运行模型差异

| 维度 | Java SDK | Python SDK |
|------|----------|------------|
| 并发 | 线程 + 阻塞调用 / 回调 | 单事件循环 `asyncio`，`async for` 消费事件 |
| 事件消费 | `session.onStream(hook)` 注册回调，`session.await()` 阻塞等待 | `session.chat()` 返回 `SessionStream`，`async for` 迭代 |
| 等待结束 | `await()` / `await(Duration)` | `await session.wait(timeout=None)` 或 `await stream.wait(timeout)`，返回 `bool`（是否在超时前结束） |
| 资源释放 | `agent.shutdown()`、`worker.stop()` | `await agent.aclose()`、`await worker.aclose()`，均支持 `async with`，幂等 |
| 时长参数 | `java.time.Duration` | `float` 秒；`worker.yml` 里可写数字（秒）或 ISO 8601 字符串（如 `PT30S`） |

一个 `TaiyiAgent` 绑定一个 flow。多会话并行时用 `asyncio` 任务并发迭代各自的流，不需要线程池。

## 类与入口对照

Java 的类名与 Python 大体同义，但不是一一对应：Python 把部分 Java 类的职责收进了 `TaiyiAgent` 的属性，部分扩展点改成了 `Protocol` 或普通基类。

| Java | Python | 差别说明 |
|------|--------|----------|
| `io.taiyiflow.sdk.TaiyiAgent` | `taiyiagent.TaiyiAgent` | Builder 改为 keyword-only 构造参数，构造时校验必填项与取值范围 |
| `AgentSession`（接口）/ `AgentSessionImpl` | `AgentSession` | Python 只有一个类 |
| `agent.newSession()` / `newSession(id)` | `agent.session()` / `agent.session(session_id)` | |
| `StreamEvent`、`ChatRequest`、`ToolCall`、`ToolResult`、`RunContext`、`ResumableCheckpoint`、`AgentLoopControlResult` | 同名，从 `taiyiagent` 导入 | 字段名改为 `snake_case` 属性，序列化仍用线上 alias；`ToolResult.success` 类型为 `bool \| None` |
| `SessionState`、`RecoveryPolicy`、`StreamProtocol`、`PermissionPolicy` | 同名，`StrEnum` | 取值字符串与 Java 一致（`readonly`、`manual`、`websocket` 等） |
| `StreamHook` | `StreamHook` | Python 的回调是 `async def`；Java 的 `onToolCallStatus` 在 Python 中没有单独回调，通过 `on_event` 读取工具事件 |
| `ToolExecutionHook` | `ToolExecutionHook` | `before`/`takeover`/`after` 三个观察点一致；`takeover` 返回 `None` 表示不接管 |
| `PermissionHook`（`Decision`、`PermissionResult`） | `PermissionHook`、`PermissionDecision`、`PermissionResult` | Java 的内部枚举与 record 在 Python 中为顶层类型；`PermissionHook.on_permission` 返回 `PermissionDecision` |
| `SessionHook` | `SessionHook` | 回调名一致：`on_start`/`on_finish`/`on_interrupt`/`on_close` |
| `FlowAdapter` | `TaiyiAgent(flow_adapter=...)` | 同步回调 `Callable[[ChatRequest], ChatRequest \| None]`；只在 chat/retry/repeat/安全 restart 的出站请求上调用，attach/resume 不经过 |
| `RequestDefaults` | `RequestDefaults` | 同名 |
| `PluginManager` / `ToolRuntime` / `ToolDispatcher` / `ApprovalBroker` | `PluginManager` / `ToolDispatcher` / `ApprovalBroker` | Python 没有 `ToolRuntime`，工具调度统一在 `ToolDispatcher` |
| `FileReportOutbox` / `InMemoryReportOutbox` / `PlatformResultReconciler` / `CheckpointToolResultsAdapter` | 同名 | |
| `ExecutionController` | `ExecutionController`（`agent.execution`） | |
| `McpToolClient` / `StdioMcpClient` / `StdioMcpManager` / `StdioMcpPolicy` / `StdioMcpServerConfig` | `StreamableHttpMcpClient` / `StdioMcpClient` / `StdioMcpManager` / `StdioMcpPolicy` / `StdioMcpServerConfig` | Java 的 HTTP MCP 客户端在 Python 中名为 `StreamableHttpMcpClient`；Python 只提供 Streamable HTTP，不提供 SSE 型 MCP 传输 |
| `CollaborationPlugin` / `SchedulePlugin` | 同名，可从 `taiyiagent` 或 `taiyiagent.collaboration` 导入 | Java 在 `TaiyiAgent.Builder` 上用 `enableCollaboration()` 打开；Python 单独构造 `CollaborationPlugin`，详见[协同连接](/collaboration) |
| `BrowserSettings` / `BrowserRuntime` / `BrowserNetworkPolicy` / `BrowserLoginGate` | `BrowserSettings` / `BrowserRuntime` / `BrowserNetworkPolicy` | Python 没有 `BrowserLoginGate` 类，登录页探测由 `BrowserSettings` 的 `login_gate_detection`/`login_path_patterns`/`sso_login_url` 控制 |
| `worker.DigitalWorker` / `WorkerRuntime` / `WorkerState` / `WorkerRole` / `Ability` | 同名，从 `taiyiagent.worker` 导入 | |
| `WorkerAuth.apiKey` / `jwt` / `persistentToken` | `WorkerAuth.api_key` / `jwt` / `persistent_token` | 工厂方法同名语义；参数一致 |
| `WorkerIdentity`（record）/ `WorkerIdentityValidator` / `WorkerRegistrar` | `WorkerIdentity`（dataclass）/ `WorkerIdentityValidator`（`Protocol`）/ `WorkerRegistrar`（`Protocol`） | `WorkerIdentity(worker_id=..., display_name=...)` 两项必填 |
| `WorkerHook` / `WorkerTaskHandler` / `TaskReporter` / `PlatformTaskReporter` / `ApprovalChannel` / `ApprovalAudit` / `SubtaskMcpResolver` / `SubtaskOrchestrator` | 同名 | Python 的回调为 `async def`；`TaskReporter.timeout()` 签名为 `(task, error, duration_ms=0)` |
| `TaskCancelledException` / `TaskTimeoutException` | `TaskCancelledError` / `TaskTimeoutError` | |
| `EncryptedFileCredentialStore` / `CredentialStore` / `PersistentCredentials` | 同名 | 需要 `worker` extra |
| `WorkerConfig` / `WorkerConfigLoader` / `DigitalWorkerMain` | `WorkerConfig`（`WorkerConfig.load(path)`）/ `taiyiagent-worker` CLI | |

REST 客户端不要求单独构造，统一挂在 `TaiyiAgent` 实例上：

| Java | Python |
|------|--------|
| `agent.sessions()` / `sessionGroups()` / `models()` / `skills()` / `memories()` / `schedules()` / `config()` / `files()` / `notifications()` | `agent.session_api` / `session_groups` / `models` / `skills` / `memories` / `schedules` / `config` / `files` / `notifications` |
| `agent.toolCallRecords()` / `suspendedToolCalls()` / `externalToolResults()` | `agent.tool_call_records` / `suspended_tools` / `external_tool_results` |
| `agent.mcpServers()` / `collaborationTasks()` / `intentions()` / `clientDirectory()` / `quotaCredits()` / `probes()` / `agentApps()` / `agentPlugins()` | `agent.mcp_servers` / `collaboration_tasks` / `intentions` / `client_directory` / `quota_credits` / `probes` / `agent_apps` / `agent_plugins` |
| `agent.executionControl()` | `agent.execution` |
| `agent.flowRuns()` | `FlowRunClient`（`taiyiagent.transport`，独立于 agent 构造） |
| `agent.getFlowMetadata()` / `refreshFlowMetadata()` | `await agent.get_flow_metadata()` / `get_flow_metadata(refresh=True)` |
| `agent.flushResumeReports()` | `await agent.flush_resume_reports()` |
| `agent.getPluginManager()` | `agent.plugins` |

方法级对照：

| Java `AgentSession` | Python `AgentSession` | 说明 |
|------|------|------|
| `chat(message)` 及带 `tweaks`/`inputFiles`/`ChatRequest` 的重载 | `chat(message, *, tweaks=None, input_files=None, request_type=None)` | 返回 `SessionStream`；传入 `ChatRequest` 时不能再带覆盖参数 |
| `pause()` / `cancel()` | `await pause()` / `cancel()` | 返回 `AgentLoopControlResult`；状态不允许时抛 `SessionConflictError` |
| `attach()` | `await attach()` | 返回事件流；不创建新 run |
| `attachWaiting(runId, waitingCallIds)` | `attach_waiting(run_id)` | 同步方法；要求会话处于 `idle`，不打开流 |
| `resume()` / `resume(checkpoint)` | `await resume()` / `resume(checkpoint)` | 返回事件流 |
| `retry()` / `repeat()` | `await retry()` / `repeat()` | 返回事件流；创建新 run |
| `approve(id)` / `deny(id, reason)` | `approve(call_id)` / `deny(call_id, reason=None)` | 同步方法，返回 `bool` |
| `interrupt()` | `await interrupt()` | 仅取消本地执行与流资源 |
| `isActive()` | `session.state` | Python 没有单独的布尔方法，按需比较 `SessionState` |
| `await()` / `await(Duration)` | `await wait(timeout=None)` | `await` 是 Python 关键字，方法名改为 `wait` |
| — | `await aclose()` | 关闭会话并停止该会话的后台进程 |
| `onStream` / `onToolExecution` / `onPermission` / `onLifecycle`（会话级） | `agent.session(session_id, stream_hooks=[...], tool_hooks=[...], permission_hooks=[...], session_hooks=[...])` | 会话级 Hook 通过 `session()` 的关键字参数传入 |

## 配置对照

### 配置层级

| Java 层 | Python 对应 |
|---------|-------------|
| `TaiyiAgent.builder()` / `DigitalWorker.builder()` | `TaiyiAgent(...)` / `DigitalWorker(...)` 的 keyword-only 构造参数 |
| `worker.yml` + `WorkerConfigLoader` / `DigitalWorkerMain` | `worker.yml` + `WorkerConfig.load(path)` / `taiyiagent-worker` CLI |
| Spring Boot starter（`taiyiflow.*`、`taiyiflow.worker.*` 属性） | 无等价物；嵌入应用时从自己的配置系统读出值再传入构造参数 |

### `TaiyiAgent` 构造参数

下表只列出有对应关系的项；Java Builder 方法名与 Python 参数名除命名风格外一致。

| Java Builder | Python 参数（默认值） | 说明 |
|--------------|----------------------|------|
| `baseUrl(...)` | `base_url`（必填） | |
| `serviceBaseUrl(...)` | `service_base_url=None` | 未指定时由 `base_url` 推导（结尾 `/taiyi/composer` 替换为 `/taiyi/backend`） |
| `apiKey(...)` / `accessToken(Supplier)` | `api_key=None` / `access_token=None` | 未提供 `access_token` 时用 `api_key` |
| `externalCredential(Supplier)` | `external_credential=None` | |
| `credentialHeaders(...)` | `credential_headers=None` | |
| `flowId(...)` | `flow_id=None` | 显式配置优先 |
| `useServerDefaultFlow()` | `flow_id=None` | 首次需要 flow 时读取 `/api/v1/config` 的默认 flow |
| `workspace(...)` | `workspace=None` | Python 默认为当前工作目录 |
| `clientId(...)` / `deviceId(...)` / `clientType(...)` | `client_id=None` / `device_id=None` / `client_type="device"` | Python 另有 `identity_path`，用于持久化自动生成的 client id |
| `connectTimeout(...)` / `requestTimeout(...)` | `connect_timeout=10.0` / `timeout=30.0` | 注意 Python 的请求超时参数名为 `timeout` |
| `streamIdleTimeout(...)` / `toolExecutionTimeout(...)` | `stream_idle_timeout=1200.0` / `tool_execution_timeout=None` | |
| `eventQueueCapacity(...)` | `event_queue_size=256` | |
| `maxSessions(...)` / `maxSessionConcurrency(...)` | `max_sessions=100` / `max_session_concurrency=None` | |
| `streamProtocol(...)` | `stream_protocol="auto"` | 可取 `auto`/`sse`/`websocket` |
| `recoveryPolicy(...)` | `recovery_policy="manual"` | |
| `recoveryMaxAttempts(...)` / `recoveryBackoff(min, max)` | `recovery_max_attempts=2` / `recovery_min_backoff=0.5`、`recovery_max_backoff=5.0` | 退避单位为秒 |
| `autoRestartOnExecutionLoss(...)` | `auto_restart_on_execution_loss=True` | |
| `permissionPolicy(...)` / `permissionHook(...)` / `permissionSettings(...)` / `permissionTimeout(...)` | `permission_policy="confirm"` / `permission_hook=None` / `permission_settings=None` / `permission_timeout=300.0` | `permission_timeout=0` 表示审批永不超时 |
| `requestDefaults(...)` | `request_defaults=None` | |
| `principalId(...)` / `actorPrincipalId(...)` | 无构造参数 | 在 `ChatRequest` 上设置 `principal_id` / `actor_principal_id` 字段 |
| `principalIdSupplier(...)` | `principal_id_supplier=None` | 请求未设置 `principal_id` 时惰性注入 |
| `instructionDirectories(...)` | `instruction_directories=()` | |
| `skillSupplier(supplier, names)` | `skill_supplier=None`、`default_skill_names=()`、`skill_manager=None` | 三者需同时提供才注册技能工具 |
| `flowAdapter(...)` | `flow_adapter=None` | |
| `onStream` / `onToolExecution` / `onPermission` / `onLifecycle` | `stream_hooks` / `tool_hooks` / `permission_hooks` / `session_hooks`（均为 `list \| None`） | 也可在构造后调用 `agent.on_stream(hook)` 等方法，返回 agent 自身，可链式调用 |
| `restClient(RestClient)` | `http_client=None`（`httpx.AsyncClient`） | 只替换 HTTP 客户端 |
| `enableCollaboration()` | 无 | 协同连接单独构造 `CollaborationPlugin`，见[协同连接](/collaboration) |
| `toolRuntime(...)` / `toolRuntimeConfig(...)` / `sseFallbackEnabled(...)` / `fallbackSessionConcurrency(...)` | 无同名参数 | Python 未提供对应的配置入口 |

### `DigitalWorker` 构造参数与 `worker.yml`

| 配置项 | Java Builder | Java `worker.yml` | Python 构造参数 | Python `worker.yml` |
|--------|--------------|-------------------|------------------|---------------------|
| 平台地址 | `baseUrl(...)` | `base-url` | `base_url` | `base-url` |
| 服务通道地址 | `serviceBaseUrl(...)` | `service-base-url` | `service_base_url` | `service-base-url` |
| 换牌基址 | `authBaseUrl(...)` | `auth-base-url` | `auth_base_url` | `auth-base-url` |
| 登录路径片段 | `loginPathPatterns(...)` | `login-path-patterns` | `login_path_patterns` | `login-path-patterns` |
| 认证 | `auth(WorkerAuth)` | `auth.type` / `auth.token-secret` / `auth.device-id` / `auth.credential-file` / `auth.key-file` / `auth.principal-credential-secret` | `auth`（必填） | 同 Java |
| 身份 | `identity(...)` 或 `workerRegistrar(...)` + `displayName(...)` | `identity.worker-id` / `identity.display-name` / `identity.role` / `identity.abilities` / `identity.principal-id` / `identity.device-name` | `identity` 或 `worker_registrar`，`display_name=""`、`role`、`abilities`、`principal_id=""`、`device_name` | 同 Java |
| 工作目录 | `workspace(...)` | `workspace` | `workspace`（必填） | `workspace` |
| 并发 | `concurrency(int)` | `execution.concurrency` | `concurrency=3` | `execution.concurrency` |
| 超时 | `connectTimeout` / `drainTimeout` / `requestTimeout` / `streamIdleTimeout` / `toolExecutionTimeout` | `execution.connect-timeout` 等同名键 | `connect_timeout=15.0` / `drain_timeout=30.0` / `request_timeout=30.0` / `stream_idle_timeout=1200.0` / `tool_execution_timeout=None` | 同 Java |
| 恢复策略 | `recoveryPolicy(...)` | `recovery-policy` | `recovery_policy="auto"` | `recovery-policy` |
| 权限 | `permissionPolicy(...)` / `permissionSettings(...)` | `permission-policy` / `permission.rules` / `permission.write-confirmation` / `permission.categories` | `permission_policy="confirm"` / `permission_settings` | 同 Java |
| 审批通道 | `approvalChannel(...)` / `approvalHandler(...)` / `approvalAudit(...)` | `approval.channel` / `extensions.approval-handler` / `extensions.approval-audit` | `approval_channel="platform"` / `approval_handler` / `approval_audit` | 同 Java |
| 内置工具 | `enableBuiltinTools(shellCommands)` | `tools.builtin-tools` / `tools.allowed-shell-commands` | `enable_builtin_tools=False` / `allowed_shell_commands=()` | 同 Java |
| 媒体理解 | `enableMediaUnderstanding()` | `tools.media` | `enable_media_tools=False` | `tools.media` |
| 介入请求 | `enableRequestUserAction()` | `tools.request-user-action.enabled` | `enable_request_user_action=False` | 同 Java |
| 定时任务工具 | `enableScheduleTools()` | `tools.schedule.enabled` | 无单独开关 | 无此键 |
| 子任务 | `subtaskMaxTasks(int)` / `subtaskMaxParallelism(int)` / `subtaskTimeout(Duration)` | `tools.subtask.max-tasks` / `max-parallelism` / `timeout` | `subtask_max_tasks=16` / `subtask_max_parallelism=4` / `subtask_timeout=3600.0` | 同 Java |
| 子任务 MCP 解析 | `subtaskMcpResolver(...)` | 无（仅 Builder） | `subtask_mcp_resolver=None` | `extensions.subtask-mcp-resolver` |
| 任务处理与回报
| 任务处理与回报 | `onTask(...)` / `taskReporter(...)` | `extensions.task-handler` / `extensions.task-reporter` | `task_handler` / `task_reporter` | 同 Java |
| Worker 回调 | `onWorker(WorkerHook)` | `extensions.hooks` | `worker_hooks=None` | 同 Java |
| 扩展加载 | — | `extensions.*` 为类名，反射加载 | — | `extensions.*` 为 `module:attr` 路径，如 `my_app.worker:MyValidator` |
| 状态与 Outbox | `stateDir(...)` / `outboxLimits(...)` | `state-dir` / `outbox.max-entries` 等 | `state_dir` / `outbox_limits` | 同 Java |
| 请求默认值 | `requestDefaults(...)` / `instructionDirectories(...)` / `defaultFlowId(...)` | `request.*` | `request_defaults` / `instruction_directories` / `default_flow_id=""` | `request.*` |
| 默认 flow | `defaultFlowId(...)` | `request.default-flow-id` | `default_flow_id=""` | `request.default-flow-id`（空值快速失败，`SERVER_DEFAULT` 解析平台默认 flow） |
| 握手类型 | `collaborationClientType(...)` | 无 | `collaboration_client_type=""` | `collaboration-client-type` |
| 健康检查 | — | 无 | 无（仅 YAML） | `health_check.port` / `health_check.host` |
| 会话并发上限 | `maxSessionConcurrency(...)` / `fallbackSessionConcurrency(...)` | `execution.max-session-concurrency` / `request.fallback-session-concurrency` | 无 | 无此键 |

`extensions.identity-validator` 在两种 YAML 中都是必填项。

关于定时任务工具：Python 没有单独开关，`schedule_*` 工具随内置工具一起注册（`enable_builtin_tools=True`，即 `tools.builtin-tools: true`），`todo_write`、`ask_user`、`session_context` 也是如此。Java 的 `BuiltinPlugins.registerAll` 只注册 Shell、File、Search，其余工具通过各自的入口单独注册。迁移时若 Java 侧只开了 `enableScheduleTools()` 而未开内置工具，Python 侧需要开启内置工具，并确认随之注册的 Shell/File 工具符合预期。

### 环境变量

SDK 本身不读取平台地址或密钥环境变量，这些变量只出现在示例与集成测试中。运行时读取的环境变量只有：

| 环境变量 | Java | Python |
|----------|------|--------|
| `TAIYIFLOW_WORKER_CONFIG` | `worker.yml` 路径；Java 还支持系统属性 `taiyiflow.worker.config`，优先级高于环境变量 | `worker.yml` 路径，默认 `worker.yml` |
| `LOG_LEVEL` | — | Worker CLI 日志级别，默认 `INFO` |
| `auth.token-secret` 等指向的变量名 | 通过 `EnvironmentSecretProvider` 读取 | `run_worker` 把 `os.environ` 整体作为 secrets 映射传入 |

YAML 中的 `*-secret` 字段填写的是环境变量名，不是凭证本身。

## 分主题迁移

### 最小流式对话

Java（与 Java SDK 的 `MinimalExample` 一致）：

```java
TaiyiAgent agent = TaiyiAgent.builder()
    .baseUrl(baseUrl)
    .apiKey(apiKey)
    .flowId(flowId)
    .build();
AgentSession session = agent.newSession();
session.onStream(new StreamHook() {
    @Override
    public void onChunk(String sessionId, String chunk) {
        System.out.print(chunk);
    }
});
session.chat("你好，请介绍一下你自己");
session.await();
agent.shutdown();
```

Python：

```python
import asyncio
import os

from taiyiagent import TaiyiAgent


async def main() -> None:
    async with TaiyiAgent(
        base_url=os.environ["TAIYIFLOW_BASE_URL"],
        api_key=os.environ["TAIYIFLOW_API_KEY"],
        flow_id=os.environ.get("TAIYIFLOW_FLOW_ID"),  # None 时使用平台默认 flow
    ) as agent:
        session = agent.session()
        async for event in session.chat("你好，请介绍一下你自己"):
            if event.message_text is not None:
                print(event.message_text, end="", flush=True)


asyncio.run(main())
```

迁移要点：

- Python 中事件流本身就是消费通道，不需要「先注册回调、再阻塞等待」的两段式。需要观察事件但不消费时再注册 `StreamHook`。
- 消息文本只从 `event.message_text` 读取，它只提取文本型 `data.chunk`。
- 如果事件由其他协程驱动，主协程用 `await session.wait()` 等待会话结束；它返回 `bool`，不返回对话结果。
- `flow_id` 不传或为 `None` 时，首次需要 flow 才请求 `/api/v1/config`；请求失败会抛出异常，不会静默回退。

### 工具接管与审批

Java 的 `onToolExecution` 在 Python 中拆成 `ToolExecutionHook` 的三个观察点，语义一致：

```java
TaiyiAgent agent = TaiyiAgent.builder()
    .baseUrl(baseUrl)
    .apiKey(apiKey)
    .onToolExecution(new ToolExecutionHook() {
        @Override
        public ToolResult takeover(String sessionId, ToolCall toolCall) {
            if ("get_weather".equals(toolCall.getName())) {
                return ToolResult.success(toolCall.getId(), Map.of("condition", "Sunny"));
            }
            return null; // 交给内置实现
        }
    })
    .onPermission(new PermissionHook() {
        @Override
        public CompletableFuture<Decision> onPermission(String sessionId, ToolCall toolCall) {
            boolean denied = Set.of("shell", "bash").contains(toolCall.getName());
            return CompletableFuture.completedFuture(denied ? Decision.DENY : Decision.ALLOW);
        }
    })
    .build();
```

```python
from taiyiagent import (
    PermissionDecision,
    PermissionHook,
    TaiyiAgent,
    ToolCall,
    ToolExecutionHook,
    ToolResult,
)


class TakeoverHook(ToolExecutionHook):
    async def takeover(self, session_id: str, tool_call: ToolCall) -> ToolResult | None:
        if tool_call.name == "get_weather":
            return ToolResult.ok(tool_call.id, {"condition": "Sunny"})
        return None  # 返回 None 才交给内置实现


class DenyShellHook(PermissionHook):
    async def on_permission(self, session_id: str, tool_call: ToolCall) -> PermissionDecision:
        if tool_call.name in {"shell", "bash"}:
            return PermissionDecision.DENY
        return PermissionDecision.ALLOW


agent = (
    TaiyiAgent(base_url=base_url, api_key=api_key)
    .on_tool(TakeoverHook())
    .on_permission(DenyShellHook())
)
```

迁移要点：

- `before` 返回 `None` 表示拒绝；`after` 返回的结果会替换原结果；`takeover` 只有返回非 `None` 才接管执行。
- Java 的 `Decision.DENY` 在 Python 中是 `PermissionDecision.DENY`；`PermissionHook.evaluate` 可覆写以附带 `reason`。
- 权限 Hook 抛出异常或耗时超过 `permission_timeout` 时，按拒绝处理，不会放行。

本地 ASK 审批：

```python
from taiyiagent import EventType


async def consume(session) -> None:
    async for event in session.chat("把当前目录的文件整理成清单并保存为 list.md"):
        if event.message_text is not None:
            print(event.message_text, end="")
        elif event.event in {EventType.CLIENT_TOOL, EventType.MCP_TOOL, EventType.BUILT_IN}:
            function = event.data["function"]
            if function["name"] == "write_file":
                session.approve(function["id"])
            else:
                session.deny(function["id"], "only write_file is allowed")
```

- `approve(call_id)` / `deny(call_id, reason=None)` 是同步方法，返回 `bool`；`False` 表示回执未知或重复，不表示「拒绝成功」。
- 等待审批超过 `permission_timeout`（默认 300 秒）时按拒绝处理：工具得到一个失败的 `ToolResult`，错误文本是带工具名与等待时长的超时说明，并照常回报平台。SDK 不会为此抛出 `ApprovalTimeoutError`——该类在包根导出，但当前没有任何代码路径抛出它，迁移时不要依赖捕获它来识别超时。排查方法见[故障排查](/troubleshooting)。
- 平台审批是 Worker 的默认通道，见[数字员工](/digital-worker)。

### 执行控制与恢复

| 操作 | Java | Python |
|------|------|--------|
| 暂停 | `session.pause()` | `await session.pause()` |
| 取消 | `session.cancel()` | `await session.cancel()` |
| 仅中断本地 | `session.interrupt()` | `await session.interrupt()` |
| 回到已有运行 | `session.attach()` | `stream = await session.attach()`，随后 `async for` |
| 从检查点恢复 | `session.resume(checkpoint)` | `stream = await session.resume(checkpoint)` |
| 重新执行 | `session.retry()` / `repeat()` | `stream = await session.retry()` / `repeat()` |
| 采纳等待中的运行 | `session.attachWaiting(runId, ids)` | `session.attach_waiting(run_id)` |

语义与 Java 一致，差别只在返回形态：Python 的恢复类方法返回新的 `SessionStream`，需要被迭代才会产生事件。不要为了「让任务跑起来」把 `attach` 改成 `chat` 重发。细节见[执行控制](/execution-control)。

### 数字员工

Java：

```java
DigitalWorker worker = DigitalWorker.builder()
    .baseUrl(baseUrl)
    .auth(WorkerAuth.apiKey(apiKey))
    .identity(new WorkerIdentity("worker-1", "Order Worker"))
    .workspace(Path.of("./worker-workspace"))
    .enableBuiltinTools(List.of("git", "ls"))
    .concurrency(3)
    .identityValidator(validator)
    .build();
worker.start();
// ...
worker.stop();
```

Python：

```python
from taiyiagent.worker import DigitalWorker, WorkerAuth, WorkerIdentity, WorkerIdentityValidator


async def run(validator: WorkerIdentityValidator) -> None:
    async with DigitalWorker(
        base_url=base_url,
        auth=WorkerAuth.api_key(api_key),
        workspace="./worker-workspace",
        identity=WorkerIdentity(worker_id="worker-1", display_name="Order Worker"),
        enable_builtin_tools=True,
        allowed_shell_commands=("git", "ls"),
        concurrency=3,
        identity_validator=validator,  # 必填：身份校验由使用方提供
    ) as worker:
        await worker.start()
        await worker.wait()  # 等待 Worker 转为 offline（例如被平台踢出）
```

迁移要点：

- `identity_validator` 是没有默认值的关键字参数，必须提供；`identity` 与 `worker_registrar` 至少提供一个。
- Java 的 `enableBuiltinTools(shellCommands)` 对应 Python 的 `enable_builtin_tools=True` 加 `allowed_shell_commands`。Python 的 Worker 默认不注册内置工具、媒体工具与介入请求，与 Java 一样需要显式开启。
- `worker.wait()` 等待 Worker 转为 `offline`；`pause()`/`resume()`/`drain(timeout)` 都是协程。
- Java Builder 的 `agentCustomizer(...)`、`maxSessionConcurrency(...)`、`fallbackSessionConcurrency(...)`、`collaborationInstanceId(...)` 在 Python 的 `DigitalWorker` 中没有对应参数。
- 命令行部署使用 `taiyiagent-worker --config worker.yml`，对应 Java 的 `DigitalWorkerMain --config worker.yml`。配置参考与完整的 YAML 示例见[数字员工](/digital-worker)。

## 异常层级

Java 的异常分散在各自的客户端类中（如 `RestClient.RestException`、`ToolResultReporter.ToolResultReportException`）。Python 把它们收拢到 `taiyiagent.errors` 的 `TaiyiFlowError` 层级下，完整树见 [API 参考](api.md#异常层级)。

| Java | Python | 说明 |
|------|--------|------|
| `RestClient.RestException` | `ApiError`（`TransportError` 子类） | `status_code`、`detail`、`detail_code`、`error_code`（来自 `X-TaiyiFlow-Error-Code` 响应头）、`method`、`path` |
| `LicenseExpiredException` | `LicenseError` 及其子类 `LicenseExpiredError`、`LicenseTerminalLimitError` | 带 `code` 与 `detail`；授权拒绝不触发重连、重试或恢复 start |
| `WorkerAuth.AuthenticationFailureException` | `AuthenticationError`（`TransportError` 子类） | |
| `ToolExecutionException` | `ToolExecutionError` | |
| — | `SessionConflictError` | 当前会话状态不允许该操作、恢复租约被占用，或并发执行会话数达到上限 |
| — | `SessionClosedError` | 对已关闭的会话执行操作 |
| — | `ConfigurationError` | 构造参数或配置文件非法；同时是 `ValueError` |
| — | `ProtocolError` | 响应或事件不符合协议 |
| `StreamClient.StreamParseException` | `ProtocolError` | |
| `McpToolClient.McpException` | `McpError` | |
| `SuspendedToolCallException` | `ApiError` | Python 没有单独的挂起调用异常类，按 `ApiError` 处理 |
| `FlowRunClient.SubmissionUnknownException` / `FlowRunTimeoutException` | `SubmissionUnknownError` / `FlowRunTimeoutError` | `taiyiagent.transport` 导出 |
| `ToolResultReporter.ToolResultReportException`、`ReportOutbox.ReportConflictException` | `RecoveryError` 及其子类 `OutboxError`、`ReportConflictError` | |
| `TaskCancelledException` / `TaskTimeoutException` / `TaskDetachedException` | `TaskCancelledError` / `TaskTimeoutError` / `TaskDetachedError` | `taiyiagent.worker` 导出 |
| — | `ApprovalTimeoutError`（`ToolExecutionError` 子类） | 已导出但当前没有抛出点，见上文「工具接管与审批」 |

所有 `TaiyiFlowError` 的消息在构造时经过脱敏：`__TOKEN__=`、`Authorization: Bearer/Basic`、`api_key`/`access_token`/`persistent_token`/`result_token` 键值（含 JSON 形式）与 URL userinfo 会被替换为 `***`。

## 迁移陷阱

1. **`await()` 改名为 `wait()`**：`await` 是 Python 关键字。`await session.wait(timeout=None)` 返回 `bool`，不返回对话结果；结果只能从事件流读取。
2. **`aclose()` 是协程**：`agent.aclose()`、`session.aclose()`、`worker.aclose()` 都必须 `await`。漏掉 `await` 不会报错，但资源不会释放。推荐用 `async with`，异常路径也能释放。
3. **不要阻塞事件循环**：`time.sleep`、同步文件 IO、同步 HTTP 客户端会卡住所有会话。改用 `await asyncio.sleep(...)`、`httpx.AsyncClient`，无法避免的阻塞调用放进 `asyncio.to_thread(...)`。
4. **Hook 不是第二条消费通道**：不要套用「回调收文本、`await` 拿结果」的双通道写法。流事件只有一个消费者；Hook 只做观察或修改。
5. **恢复类方法返回新的流**：`attach()`/`resume()`/`retry()`/`repeat()` 的返回值必须被迭代，否则不会产生任何事件。
6. **`approve`/`deny` 返回 `bool`**：`False` 表示回执未知或重复，不是「拒绝成功」。
7. **`worker.yml` 的未知键被静默忽略**：Java 的 `WorkerConfigLoader` 遇到未知字段直接报错，Python 的 `WorkerConfig.load` 只读取认识的键。从 Java 复制 YAML 后，`tools.schedule.enabled`、`execution.max-session-concurrency`、`request.fallback-session-concurrency` 这些 Python 不支持的键不会生效也不会报错，需要删除并改用其他方式实现同样约束。
8. **YAML 键名的连字符会被替换为下划线**：`worker.yml` 的键在读取时把 `-` 统一替换为 `_`，因此 `drain-timeout` 与 `drain_timeout` 都能识别。文档中的键名除 `health_check` 段外都使用 kebab-case，迁移时保持一致即可。
9. **YAML 1.1 布尔陷阱**：`request.image-generation` 等取值为 `on`/`off` 的字符串必须加引号（`"on"`），否则会被解析为布尔值。
10. **`READONLY` 是白名单**：从早期 Java 版本迁移时注意，READONLY 下只放行只读名单内的工具，MCP 工具与自定义工具默认被拒绝，需要显式 allow 规则。
11. **不要按错误文本分支**：使用 `except ApiError as exc: exc.status_code`、`exc.detail_code` 或 `exc.error_code`，不要判断本地化文本。
12. **`ToolResult.success` 可能为 `None`**：类型是 `bool | None`，挂起（SUSPEND）结果没有成功标记，不要直接当布尔值使用。
13. **Worker 单实例约束不变**：同一 workerId 仅运行一个实例；Python 同样不提供主备、选举或 fencing。
14. **凭证治理不变**：API Key、JWT、accessToken、persistentToken 不写入 workspace 或普通 state；持久令牌只放 `EncryptedFileCredentialStore`（`worker` extra）。

## 功能覆盖对照

Python SDK 覆盖 Java SDK 的主要能力：默认 Flow 对话、媒体理解、SKILL 供应与技能管理工具、可选浏览器运行时、stdio 与 Streamable HTTP MCP、受控子任务、协同连接与定时任务、License 授权硬限制适配、数字员工与 CLI 部署。

做法不同或未提供的能力，以源码核对结果为准：

- **Spring Boot starter**：Python 没有等价物。
- **HTTP MCP 传输**：Python 只实现 Streamable HTTP，不提供 SSE 型 MCP 传输与管理面接口，见 [MCP](/mcp)。
- **`TaiyiAgent` 上的协同开关**：Java 用 `enableCollaboration()`；Python 单独构造 `CollaborationPlugin`。
- **`ScheduleClient.getRun`**：Java 提供该方法；后端 `agent_client.py` 的 schedule runs 路由只有 `report` 与 `cancel`，没有查询单条运行记录的路由，Python 的 `ScheduleClient` 只提供 `runs`（列表）与 `report`。
- **`Worker` 的会话并发上限**：Java 的 `maxSessionConcurrency`/`fallbackSessionConcurrency` 及对应 YAML 键在 Python 的 `DigitalWorker` 中没有对应项；会话级上限可在 `TaiyiAgent` 上用 `max_session_concurrency` 设置。
- **`DigitalWorker.agentCustomizer`**：Python 没有等价参数。
- **技能 ZIP 上传字段**：两端一致，均为 `package_file`。

以上行为均有离线自动化测试覆盖，但尚未在真实平台上逐一验证；涉及后端路由与平台行为的条目以联调结果为准。

## 相关文档

- [快速开始](getting-started.md)
- [智能体与会话](agent-and-session.md)
- [执行控制](execution-control.md)
- [Hook 与权限](hooks.md)
- [数字员工](digital-worker.md)
- [协同连接](collaboration.md)
- [协议说明](protocol.md)
- [API 参考](api.md)
- [故障排查](troubleshooting.md)
